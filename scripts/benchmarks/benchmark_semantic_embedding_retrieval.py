"""Verify deterministic Shortlisting and benchmark downstream CV semantic retrieval separately."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import math
import os
import platform
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Iterator, Mapping, TextIO


REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "src"))
os.environ.setdefault("HF_HUB_OFFLINE", "1")

from fitcv import embeddings as embeddings_module  # noqa: E402
from fitcv import evidence as evidence_module  # noqa: E402
from fitcv import pipeline_stage_runner  # noqa: E402
from fitcv import shortlist_selection  # noqa: E402
from fitcv.contracts import (  # noqa: E402
    SHORTLIST_PROOF_RETRIEVAL_MODE,
    SHORTLIST_SEMANTIC_DEFERRED_REASON,
)
from fitcv.embeddings import (  # noqa: E402
    DEFAULT_SENTENCE_TRANSFORMERS_MODEL,
    DEFAULT_SENTENCE_TRANSFORMERS_REVISION,
    build_job_summary_text,
    generate_embedding_with_metadata,
)


DIMENSION = 384
MODEL = DEFAULT_SENTENCE_TRANSFORMERS_MODEL
REVISION = DEFAULT_SENTENCE_TRANSFORMERS_REVISION
CONFIG = {
    "evidence_retrieval": {
        "semantic_alignment": {
            "enabled": True,
            "embedding_backend": "sentence_transformers",
            "model": MODEL,
            "embedding_model_revision": REVISION,
            "embedding_dimension": DIMENSION,
            "request_timeout_seconds": 120,
        }
    }
}

CASES = [
    {
        "id": "python_api",
        "language": "en",
        "query": "Need an engineer who builds Python REST APIs with FastAPI and PostgreSQL for production services.",
        "expected_candidate": "fastapi_postgres",
        "candidates": [
            ("fastapi_postgres", "Built and maintained high-throughput REST APIs in Python using FastAPI and PostgreSQL."),
            ("python_reporting", "Produced recurring marketing dashboards using Python and pandas."),
            ("java_api", "Built production REST APIs in Java with Spring Boot and PostgreSQL."),
            ("brand_design", "Designed brand identities and creative campaigns for retail brands."),
        ],
    },
    {
        "id": "german_to_english_ml",
        "language": "de-en",
        "query": "Entwicklung und Bereitstellung von Machine-Learning-Modellen mit Python und PyTorch.",
        "expected_candidate": "english_pytorch_ml",
        "candidates": [
            ("english_pytorch_ml", "Developed and deployed machine learning models in Python using PyTorch."),
            ("german_web", "Entwicklung von Webseiten mit JavaScript und React."),
            ("python_reporting_2", "Analysed business data with Python and pandas for weekly reports."),
            ("r_tensorflow", "Trained neural networks in R using TensorFlow."),
        ],
    },
    {
        "id": "qualified_kubernetes",
        "language": "en-qualified",
        "query": "At least five years of production Kubernetes operations experience supporting reliable cloud services.",
        "expected_candidate": "six_years_production_kubernetes",
        "candidates": [
            (
                "six_years_production_kubernetes",
                "Operated Kubernetes in production for six years, including cluster reliability, deployments, and incident response.",
            ),
            ("one_month_kubernetes", "Used Kubernetes for one month in a university project."),
            ("production_ec2_no_kubernetes", "Managed production operations for six years on AWS EC2, without Kubernetes."),
            ("internship_kubernetes", "Configured production Kubernetes for a two-week internship, then moved to non-cloud work."),
        ],
    },
]

_CONCEPT_CLUSTERS: tuple[tuple[int, tuple[str, ...]], ...] = (
    (0, ("python", "fastapi", "rest", "api", "apis", "backend", "service", "services", "saas")),
    (1, ("sql", "postgresql", "data", "pipeline", "pipelines", "analytics", "reporting", "dateningenieur", "datenpipelines", "entwicklung")),
    (2, ("machine", "learning", "pytorch", "tensorflow", "neural", "modellen")),
    (3, ("kubernetes", "cluster", "cloud", "infrastructure", "operations")),
    (4, ("rust", "systems", "low-latency")),
    (5, ("java", "spring", "boot")),
    (6, ("finance", "accounting", "ifrs", "tax", "audit", "controller")),
    (7, ("brand", "design", "figma", "creative", "campaigns")),
)


class ProgressReporter:
    """Emit throttled, flushed progress lines to stderr without polluting stdout."""

    def __init__(
        self,
        stream: TextIO | None = None,
        *,
        min_interval_seconds: float = 0.25,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._stream = stream if stream is not None else sys.stderr
        self._min_interval_seconds = max(0.0, float(min_interval_seconds))
        self._clock = clock or time.monotonic
        self._started_at = self._clock()
        self._last_throttled_emit_at: float | None = None
        self.emitted_count = 0

    def emit(self, phase: str, message: str, *, force: bool = False, **fields: Any) -> bool:
        now = self._clock()
        if (
            not force
            and self._last_throttled_emit_at is not None
            and (now - self._last_throttled_emit_at) < self._min_interval_seconds
        ):
            return False
        elapsed_ms = round(max(0.0, (now - self._started_at) * 1000.0), 1)
        extras = " ".join(f"{key}={value}" for key, value in fields.items() if value is not None)
        prefix = f"[benchmark-progress] phase={phase} elapsed_ms={elapsed_ms}"
        line = f"{prefix} {extras} {message}\n" if extras else f"{prefix} {message}\n"
        self._stream.write(line)
        self._stream.flush()
        self._last_throttled_emit_at = now
        self.emitted_count += 1
        return True


class _StageProgressAdapter:
    """Forward pipeline stage reporter events to throttled stderr progress."""

    def __init__(self, progress: ProgressReporter | None, phase: str) -> None:
        self._progress = progress
        self._phase = phase

    def emit(self, stage: str, level: str, message: str, payload: Mapping[str, Any] | None = None) -> None:
        if self._progress is not None:
            self._progress.emit(self._phase, message, stage=stage, level=level)


class _ControlledTokenizer:
    def encode(self, text: str, add_special_tokens: bool = True) -> list[int]:
        del add_special_tokens
        tokens = [token for token in str(text).split() if token]
        return list(range(max(1, len(tokens))))


class _ControlledSemanticModel:
    """Deterministic local-shape test model used only when controlled mode is active."""

    def __init__(self, *, step_delay_ms: float = 0.0, dimension: int = DIMENSION) -> None:
        self.tokenizer = _ControlledTokenizer()
        self.max_seq_length = 128
        self._step_delay_seconds = max(0.0, float(step_delay_ms)) / 1000.0
        self._dimension = dimension

    def _vector_for_text(self, text: str) -> list[float]:
        lowered = " ".join(str(text).casefold().split())
        tokens = {
            part.strip(".,;:()[]{}\"'/-")
            for part in lowered.split()
            if part.strip(".,;:()[]{}\"'/-")
        }
        vector = [0.0] * self._dimension
        cluster_width = 16
        for cluster_idx, keywords in _CONCEPT_CLUSTERS:
            overlap = sum(1 for kw in keywords if kw in tokens or kw in lowered)
            if overlap:
                weight = float(overlap)
                start = cluster_idx * cluster_width
                for offset in range(cluster_width):
                    vector[start + offset] += weight
        # Give Systems Engineer (Rust) moderate overlap with backend cluster to verify
        # factual-support checks cannot promote high semantic similarity to supported.
        if "rust" in tokens:
            for offset in range(8):
                vector[offset] += 1.5
        digest = hashlib.sha256(lowered.encode("utf-8")).digest()
        residual_start = len(_CONCEPT_CLUSTERS) * cluster_width
        for idx in range(residual_start, self._dimension):
            byte = digest[(idx - residual_start) % len(digest)]
            vector[idx] = ((float(byte) / 127.5) - 1.0) * 0.05
        norm = math.sqrt(sum(val * val for val in vector))
        if norm <= 0.0:
            vector[0] = 1.0
            return vector
        return [val / norm for val in vector]

    def encode(
        self,
        texts: list[str],
        convert_to_numpy: bool = True,
        normalize_embeddings: bool = False,
        show_progress_bar: bool = False,
    ) -> list[list[float]]:
        del convert_to_numpy, normalize_embeddings, show_progress_bar
        if self._step_delay_seconds > 0.0:
            time.sleep(self._step_delay_seconds)
        return [self._vector_for_text(text) for text in texts]


def cosine_similarity(left: list[float], right: list[float]) -> float:
    dot = sum(a * b for a, b in zip(left, right, strict=True))
    left_norm = math.sqrt(sum(value * value for value in left))
    right_norm = math.sqrt(sum(value * value for value in right))
    return dot / (left_norm * right_norm)


def _latency_summary(values_ms: list[float]) -> dict[str, Any]:
    if not values_ms:
        return {"count": 0, "mean": None, "p95": None, "total": 0.0}
    ordered = sorted(values_ms)
    p95_index = max(0, math.ceil(len(ordered) * 0.95) - 1)
    return {
        "count": len(ordered),
        "mean": round(sum(ordered) / len(ordered), 3),
        "p95": round(ordered[p95_index], 3),
        "total": round(sum(ordered), 3),
    }


def embed(text: str, observations: list[float]) -> list[float]:
    started = time.perf_counter()
    result = generate_embedding_with_metadata(text, CONFIG)
    observations.append((time.perf_counter() - started) * 1000.0)
    vector = result.get("embedding")
    if not result.get("available") or not isinstance(vector, list) or len(vector) != DIMENSION:
        raise RuntimeError(
            "Offline embedding unavailable: "
            + str(result.get("failure_reason") or "invalid_vector")
        )
    if result.get("backend_id") != "sentence_transformers":
        raise RuntimeError("The baseline did not use the requested local embedding backend.")
    return [float(value) for value in vector]


def run_baseline(
    *,
    progress: ProgressReporter | None = None,
    allow_unavailable: bool = False,
) -> dict[str, Any]:
    os.environ["HF_HUB_OFFLINE"] = "1"
    if progress is not None:
        progress.emit("synthetic_model_smoke", "starting synthetic MiniLM smoke test", force=True)

    latencies_ms: list[float] = []
    results: list[dict[str, Any]] = []
    all_texts = sorted(
        {
            text
            for case in CASES
            for text in [case["query"], *(candidate[1] for candidate in case["candidates"])]
        }
    )

    model_load_started = time.perf_counter()
    model_load_error: Exception | None = None
    try:
        embeddings_module._load_sentence_transformer_model(MODEL, REVISION)
    except Exception as exc:
        model_load_error = exc
    model_load_ms = round((time.perf_counter() - model_load_started) * 1000.0, 3)

    if model_load_error is not None and allow_unavailable:
        if progress is not None:
            progress.emit(
                "synthetic_model_smoke",
                f"local model unavailable ({type(model_load_error).__name__})",
                force=True,
                model_load_ms=model_load_ms,
            )
        return {
            "label": "synthetic_model_smoke_test",
            "schema_version": "semantic_embedding_retrieval_baseline_v1",
            "available": False,
            "failure_type": type(model_load_error).__name__,
            "failure_reason": "local_model_unavailable",
            "cold_start_ms": {"model_load_ms": model_load_ms, "first_embedding_ms": None},
            "configuration": {
                "backend": "sentence_transformers",
                "model": MODEL,
                "model_revision": REVISION,
                "dimension": DIMENSION,
                "local_embedding_requests": 0,
                "online_provider_requests": 0,
            },
            "interpretation": (
                "Synthetic retrieval smoke test only; local model runtime was unavailable in this environment."
            ),
        }

    vectors: dict[str, list[float]] = {}
    for index, text in enumerate(all_texts, start=1):
        try:
            vectors[text] = embed(text, latencies_ms)
        except RuntimeError as exc:
            if allow_unavailable:
                if progress is not None:
                    progress.emit(
                        "synthetic_model_smoke",
                        f"embedding unavailable ({exc})",
                        force=True,
                    )
                return {
                    "label": "synthetic_model_smoke_test",
                    "schema_version": "semantic_embedding_retrieval_baseline_v1",
                    "available": False,
                    "failure_type": "RuntimeError",
                    "failure_reason": str(exc),
                    "cold_start_ms": {"model_load_ms": model_load_ms, "first_embedding_ms": None},
                    "configuration": {
                        "backend": "sentence_transformers",
                        "model": MODEL,
                        "model_revision": REVISION,
                        "dimension": DIMENSION,
                        "local_embedding_requests": len(latencies_ms),
                        "online_provider_requests": 0,
                    },
                    "interpretation": (
                        "Synthetic retrieval smoke test only; local model runtime was unavailable in this environment."
                    ),
                }
            raise
        if progress is not None:
            progress.emit(
                "synthetic_model_smoke",
                f"embedded {index}/{len(all_texts)} texts",
                force=(index == 1 or index == len(all_texts)),
                completed=index,
                total=len(all_texts),
            )

    for case in CASES:
        query_vector = vectors[case["query"]]
        ranked = [
            {
                "candidate_id": candidate_id,
                "similarity": round(cosine_similarity(query_vector, vectors[text]), 6),
            }
            for candidate_id, text in case["candidates"]
        ]
        ranked.sort(key=lambda item: (-item["similarity"], item["candidate_id"]))
        rank_by_id = {item["candidate_id"]: index + 1 for index, item in enumerate(ranked)}
        results.append(
            {
                "id": case["id"],
                "language": case["language"],
                "expected_candidate": case["expected_candidate"],
                "expected_rank": rank_by_id[case["expected_candidate"]],
                "top_k": ranked,
                "incidental_candidate_scores": {
                    candidate_id: next(item["similarity"] for item in ranked if item["candidate_id"] == candidate_id)
                    for candidate_id in ("one_month_kubernetes", "production_ec2_no_kubernetes")
                    if candidate_id in rank_by_id
                },
            }
        )

    denominator = len(results)
    first_embedding_ms = round(latencies_ms[0], 3) if latencies_ms else None
    subsequent_ms = latencies_ms[1:] if len(latencies_ms) > 1 else []
    full_latency = _latency_summary(latencies_ms)
    subsequent_latency = _latency_summary(subsequent_ms)
    if progress is not None:
        progress.emit("synthetic_model_smoke", "completed synthetic smoke test", force=True)

    return {
        "label": "synthetic_model_smoke_test",
        "schema_version": "semantic_embedding_retrieval_baseline_v1",
        "available": True,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "runtime": {
            "python": platform.python_version(),
            "platform": platform.platform(),
            "hf_hub_offline": os.environ.get("HF_HUB_OFFLINE"),
        },
        "configuration": {
            "backend": "sentence_transformers",
            "model": MODEL,
            "model_revision": REVISION,
            "dimension": DIMENSION,
            "local_embedding_requests": len(all_texts),
            "online_provider_requests": 0,
        },
        "cold_start_ms": {
            "model_load_ms": model_load_ms,
            "first_embedding_ms": first_embedding_ms,
        },
        "subsequent_embedding_latency_ms": subsequent_latency,
        "metrics": {
            "query_count": denominator,
            "recall_at_1": round(sum(item["expected_rank"] <= 1 for item in results) / denominator, 4),
            "recall_at_3": round(sum(item["expected_rank"] <= 3 for item in results) / denominator, 4),
            "false_top_1_matches": sum(item["expected_rank"] != 1 for item in results),
            "german_to_english_expected_rank": next(
                item["expected_rank"] for item in results if item["id"] == "german_to_english_ml"
            ),
            "embedding_latency_ms": {
                "mean": full_latency["mean"],
                "p95": full_latency["p95"],
                "total": full_latency["total"],
            },
        },
        "cases": results,
        "interpretation": (
            "Synthetic retrieval smoke test only. Similarity prioritizes evidence; it does not prove "
            "duration, production context, qualification, or factual support."
        ),
    }


def build_shortlisting_fixture() -> dict[str, Any]:
    """Build a bounded, labeled, non-sensitive fixture for the active Shortlisting path."""
    source_doc_id = "doc-fixture-shortlist-v1"
    profile = {
        "schema_version": "candidate-profile.v2",
        "source_documents": [
            {
                "id": source_doc_id,
                "origin": "uploaded",
                "filename": "synthetic-candidate.md",
                "media_type": "text/markdown",
                "sha256": "0" * 64,
                "parser": {"name": "fitcv-fixture", "version": "v1"},
            }
        ],
        "name": "Jordan Example",
        "summary": "Backend and data engineer building Python REST APIs and SQL pipelines.",
        "experiences": [
            {
                "id": "exp-backend",
                "role": "Senior Backend Engineer",
                "company": "Northwind Systems",
                "start": "2021-01",
                "end": "2024-12",
                "source_refs": [{"document_id": source_doc_id, "locator": {"kind": "markdown_lines", "start": 1, "end": 10}}],
                "evidence": [
                    {
                        "id": "ev-backend-api",
                        "kind": "work_achievement",
                        "title": "Python FastAPI Services",
                        "text": "Built production REST APIs and backend services in Python using FastAPI and PostgreSQL.",
                        "source_refs": [{"document_id": source_doc_id, "locator": {"kind": "markdown_lines", "start": 3, "end": 5}}],
                    }
                ],
            },
            {
                "id": "exp-data",
                "role": "Data Engineer",
                "company": "Contoso Analytics",
                "start": "2019-01",
                "end": "2020-12",
                "source_refs": [{"document_id": source_doc_id, "locator": {"kind": "markdown_lines", "start": 11, "end": 20}}],
                "evidence": [
                    {
                        "id": "ev-data-sql",
                        "kind": "work_responsibility",
                        "title": "Analytics Data Pipelines",
                        "text": "Designed data pipelines for analytics reporting using SQL, Python, and PostgreSQL.",
                        "source_refs": [{"document_id": source_doc_id, "locator": {"kind": "markdown_lines", "start": 13, "end": 15}}],
                    }
                ],
            },
        ],
        "projects": [
            {
                "id": "proj-k8s",
                "name": "University Coursework Cluster",
                "source_refs": [{"document_id": source_doc_id, "locator": {"kind": "markdown_lines", "start": 21, "end": 26}}],
                "evidence": [
                    {
                        "id": "ev-proj-k8s",
                        "kind": "project_highlight",
                        "title": "Coursework Cluster",
                        "text": "Used Kubernetes for one month in a university project.",
                        "source_refs": [{"document_id": source_doc_id, "locator": {"kind": "markdown_lines", "start": 22, "end": 24}}],
                    }
                ],
            }
        ],
        "education": [],
        "certifications": [],
        "languages": [],
        "achievements": [],
        "volunteering": [],
        "interests": [],
        "skills": [
            {"id": "skill-python", "name": "Python", "origin": "extracted_explicit", "confidence": 0.99, "support_status": "supported", "evidence_refs": ["ev-backend-api", "ev-data-sql"]},
            {"id": "skill-fastapi", "name": "FastAPI", "origin": "extracted_explicit", "confidence": 0.99, "support_status": "supported", "evidence_refs": ["ev-backend-api"]},
            {"id": "skill-postgres", "name": "PostgreSQL", "origin": "extracted_explicit", "confidence": 0.99, "support_status": "supported", "evidence_refs": ["ev-backend-api", "ev-data-sql"]},
            {"id": "skill-sql", "name": "SQL", "origin": "extracted_explicit", "confidence": 0.99, "support_status": "supported", "evidence_refs": ["ev-data-sql"]},
            {"id": "skill-k8s", "name": "Kubernetes", "origin": "extracted_explicit", "confidence": 0.95, "support_status": "supported", "evidence_refs": ["ev-proj-k8s"]},
        ],
        "role_families": [
            {"id": "rf-backend", "name": "backend_engineering", "origin": "extracted_explicit", "confidence": 0.99, "support_status": "supported", "evidence_refs": ["ev-backend-api"]},
            {"id": "rf-data", "name": "data_engineering", "origin": "extracted_explicit", "confidence": 0.99, "support_status": "supported", "evidence_refs": ["ev-data-sql"]},
        ],
        "domain_tags": [
            {"id": "dom-saas", "name": "saas", "origin": "extracted_explicit", "confidence": 0.99, "support_status": "supported", "evidence_refs": ["ev-backend-api"]},
            {"id": "dom-fintech", "name": "fintech", "origin": "extracted_explicit", "confidence": 0.99, "support_status": "supported", "evidence_refs": ["ev-data-sql"]},
        ],
        "responsibility_themes": [
            {"id": "rt-api", "name": "api_services", "origin": "extracted_explicit", "confidence": 0.99, "support_status": "supported", "evidence_refs": ["ev-backend-api"]},
            {"id": "rt-pipelines", "name": "data_pipelines", "origin": "extracted_explicit", "confidence": 0.99, "support_status": "supported", "evidence_refs": ["ev-data-sql"]},
        ],
    }

    jobs = [
        {
            "canonical_job_identity": "fixture-job-strong-python-api",
            "job_url": "fixture://shortlist/strong-python-api",
            "title": "Backend Engineer (Python / FastAPI)",
            "job_family": "backend_engineering",
            "domain": "saas",
            "required_skills": ["Python", "FastAPI", "PostgreSQL"],
            "responsibilities": ["Build REST APIs and backend services"],
            "responsibility_entities": [
                {"source_requirement_id": "resp-api", "text": "Build REST APIs and backend services"}
            ],
            "strong_fit": True,
            "forbidden_supported_requirements": [],
            "case_kind": "strong_fit_direct",
        },
        {
            "canonical_job_identity": "fixture-job-strong-data-platform",
            "job_url": "fixture://shortlist/strong-data-platform",
            "title": "Data Platform Engineer",
            "job_family": "data_engineering",
            "domain": "fintech",
            "required_skills": ["Python", "SQL", "PostgreSQL"],
            "responsibilities": ["Design data pipelines for analytics reporting"],
            "responsibility_entities": [
                {"source_requirement_id": "resp-pipelines", "text": "Design data pipelines for analytics reporting"}
            ],
            "strong_fit": True,
            "forbidden_supported_requirements": [],
            "case_kind": "strong_fit_shared_skills",
        },
        {
            "canonical_job_identity": "fixture-job-strong-de-multilingual",
            "job_url": "fixture://shortlist/strong-de-multilingual",
            "title": "Dateningenieur (Python / SQL)",
            "job_family": "data_engineering",
            "domain": "fintech",
            "required_skills": ["Python", "SQL"],
            "responsibilities": ["Design data pipelines for analytics reporting"],
            "responsibility_entities": [
                {"source_requirement_id": "resp-de-pipelines", "text": "Design data pipelines for analytics reporting"}
            ],
            "strong_fit": True,
            "forbidden_supported_requirements": [],
            "case_kind": "strong_fit_multilingual",
        },
        {
            "canonical_job_identity": "fixture-job-trap-qualified-k8s",
            "job_url": "fixture://shortlist/trap-qualified-k8s",
            "title": "Cloud Infrastructure Engineer",
            "job_family": "platform_engineering",
            "domain": "cloud",
            "required_skills": ["5+ years of production Kubernetes", "Python"],
            "responsibilities": ["Operate multi-region Kubernetes clusters in production"],
            "strong_fit": False,
            "forbidden_supported_requirements": ["required_skill:5+_years_of_production_kubernetes"],
            "case_kind": "factual_support_qualifier_trap",
        },
        {
            "canonical_job_identity": "fixture-job-trap-unsupported-rust",
            "job_url": "fixture://shortlist/trap-unsupported-rust",
            "title": "Systems Engineer (Rust)",
            "job_family": "systems_engineering",
            "domain": "infrastructure",
            "required_skills": ["Rust", "PostgreSQL"],
            "responsibilities": ["Build low-latency Rust services"],
            "strong_fit": False,
            "forbidden_supported_requirements": ["required_skill:rust"],
            "case_kind": "factual_support_unsupported_skill_trap",
        },
        {
            "canonical_job_identity": "fixture-job-negative-finance",
            "job_url": "fixture://shortlist/negative-finance",
            "title": "Financial Controller",
            "job_family": "finance",
            "domain": "accounting",
            "required_skills": ["IFRS Accounting", "Tax Audit"],
            "responsibilities": ["Prepare statutory financial statements"],
            "strong_fit": False,
            "forbidden_supported_requirements": [
                "required_skill:ifrs_accounting",
                "required_skill:tax_audit",
            ],
            "case_kind": "negative_control",
        },
    ]

    return {
        "fixture_id": "semantic_shortlisting_verification_v1",
        "non_sensitive": True,
        "admission_capacity": 3,
        "profile": profile,
        "jobs": jobs,
    }


def _shortlist_config(*, failure_budget: int = 3) -> dict[str, Any]:
    return {
        "pipeline": {
            "retrieval_strategy": "hybrid_rrf_v1",
            "shortlist_strategy": "core_pareto_evidence_v1",
            "shortlist_policy": "requirement_aware_v1",
            "evidence_top_k": 3,
        },
        "evidence_retrieval": {
            "semantic_alignment": {
                "enabled": True,
                "embedding_backend": "sentence_transformers",
                "model": MODEL,
                "embedding_model_revision": REVISION,
                "embedding_dimension": DIMENSION,
                "request_timeout_seconds": 120,
                "max_retries": 0,
                "failure_budget": failure_budget,
            }
        },
    }


@contextlib.contextmanager
def _instrument_retrieval_run(
    *,
    stage_started: float,
    total_jobs: int,
    phase: str,
    progress: ProgressReporter | None,
    model_loader: Callable[[str, str | None], Any] | None = None,
    embed_error: Exception | None = None,
) -> Iterator[dict[str, Any]]:
    metrics: dict[str, Any] = {
        "first_job_retrieval_ms": None,
        "first_assessment_ms": None,
        "model_load_calls": 0,
        "model_load_ms": 0.0,
        "prepare_input_calls": 0,
        "local_token_count_calls": 0,
        "remote_token_count_calls": 0,
        "generate_embedding_calls": 0,
        "provider_embedding_calls": 0,
        "provider_inference_ms": 0.0,
        "jobs_retrieved": 0,
        "semantic_requested_jobs": 0,
        "semantic_enabled_jobs": 0,
        "semantic_disabled_jobs": 0,
        "semantic_deferred_jobs": 0,
        "semantic_refreshable_degradation_jobs": 0,
        "disabled_reasons": set(),
        "execution_modes": set(),
    }

    orig_load = embeddings_module._load_sentence_transformer_model
    orig_prepare = embeddings_module.prepare_embedding_input
    orig_local_tokens = embeddings_module._local_model_token_info
    orig_gemini_tokens = embeddings_module._count_gemini_input_tokens
    orig_generate_emb = embeddings_module.generate_embedding_with_metadata
    orig_evidence_generate = evidence_module.generate_embedding_with_metadata
    orig_st_embed = embeddings_module._sentence_transformer_embedding
    orig_gemini_embed = embeddings_module._gemini_embedding
    orig_retrieve_bundle = pipeline_stage_runner.retrieve_evidence_bundle
    orig_assess = shortlist_selection.assess_requirement_occurrences

    def wrapped_load(model_name: str, revision: str | None) -> Any:
        metrics["model_load_calls"] += 1
        started = time.perf_counter()
        try:
            if model_loader is not None:
                return model_loader(model_name, revision)
            return orig_load(model_name, revision)
        finally:
            metrics["model_load_ms"] += (time.perf_counter() - started) * 1000.0

    def wrapped_prepare(*args: Any, **kwargs: Any) -> dict[str, Any]:
        metrics["prepare_input_calls"] += 1
        return orig_prepare(*args, **kwargs)

    def wrapped_local_tokens(text: str, model_name: str, revision: str | None) -> tuple[int, int]:
        metrics["local_token_count_calls"] += 1
        return orig_local_tokens(text, model_name, revision)

    def wrapped_gemini_tokens(*args: Any, **kwargs: Any) -> int:
        metrics["remote_token_count_calls"] += 1
        return orig_gemini_tokens(*args, **kwargs)

    def wrapped_generate(*args: Any, **kwargs: Any) -> dict[str, Any]:
        metrics["generate_embedding_calls"] += 1
        return orig_generate_emb(*args, **kwargs)

    def wrapped_st_embed(text: str, model_name: str, revision: str | None) -> list[float]:
        metrics["provider_embedding_calls"] += 1
        started = time.perf_counter()
        try:
            if embed_error is not None:
                raise embed_error
            return orig_st_embed(text, model_name, revision)
        finally:
            metrics["provider_inference_ms"] += (time.perf_counter() - started) * 1000.0

    def wrapped_gemini_embed(*args: Any, **kwargs: Any) -> list[float]:
        metrics["provider_embedding_calls"] += 1
        started = time.perf_counter()
        try:
            return orig_gemini_embed(*args, **kwargs)
        finally:
            metrics["provider_inference_ms"] += (time.perf_counter() - started) * 1000.0

    def wrapped_retrieve_bundle(*args: Any, **kwargs: Any) -> dict[str, Any]:
        bundle = orig_retrieve_bundle(*args, **kwargs)
        metrics["jobs_retrieved"] += 1
        if metrics["first_job_retrieval_ms"] is None:
            metrics["first_job_retrieval_ms"] = round((time.perf_counter() - stage_started) * 1000.0, 3)
        alignment = dict(bundle.get("semantic_alignment") or {})
        if alignment.get("requested_enabled"):
            metrics["semantic_requested_jobs"] += 1
        if alignment.get("execution_mode"):
            metrics["execution_modes"].add(str(alignment["execution_mode"]))
        if (
            alignment.get("execution_mode") == SHORTLIST_PROOF_RETRIEVAL_MODE
            and alignment.get("disabled_reason") == SHORTLIST_SEMANTIC_DEFERRED_REASON
            and not alignment.get("refreshable_degradation")
            and not alignment.get("lexical_fallback_channels")
        ):
            metrics["semantic_deferred_jobs"] += 1
        if alignment.get("refreshable_degradation"):
            metrics["semantic_refreshable_degradation_jobs"] += 1
        if alignment.get("enabled"):
            metrics["semantic_enabled_jobs"] += 1
        else:
            metrics["semantic_disabled_jobs"] += 1
            if alignment.get("disabled_reason"):
                metrics["disabled_reasons"].add(str(alignment["disabled_reason"]))
        if progress is not None:
            job_index = metrics["jobs_retrieved"]
            progress.emit(
                phase,
                f"retrieved job {job_index}/{total_jobs}",
                force=(job_index == 1 or job_index == total_jobs),
                job_index=job_index,
                total_jobs=total_jobs,
            )
        return bundle

    def wrapped_assess(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        result = orig_assess(*args, **kwargs)
        if metrics["first_assessment_ms"] is None:
            metrics["first_assessment_ms"] = round((time.perf_counter() - stage_started) * 1000.0, 3)
            if progress is not None:
                progress.emit(
                    phase,
                    "first requirement assessment completed",
                    force=True,
                    time_to_first_assessment_ms=metrics["first_assessment_ms"],
                )
        return result

    embeddings_module._load_sentence_transformer_model = wrapped_load
    embeddings_module.prepare_embedding_input = wrapped_prepare
    embeddings_module._local_model_token_info = wrapped_local_tokens
    embeddings_module._count_gemini_input_tokens = wrapped_gemini_tokens
    embeddings_module.generate_embedding_with_metadata = wrapped_generate
    evidence_module.generate_embedding_with_metadata = wrapped_generate
    embeddings_module._sentence_transformer_embedding = wrapped_st_embed
    embeddings_module._gemini_embedding = wrapped_gemini_embed
    pipeline_stage_runner.retrieve_evidence_bundle = wrapped_retrieve_bundle
    shortlist_selection.assess_requirement_occurrences = wrapped_assess
    try:
        yield metrics
    finally:
        embeddings_module._load_sentence_transformer_model = orig_load
        embeddings_module.prepare_embedding_input = orig_prepare
        embeddings_module._local_model_token_info = orig_local_tokens
        embeddings_module._count_gemini_input_tokens = orig_gemini_tokens
        embeddings_module.generate_embedding_with_metadata = orig_generate_emb
        evidence_module.generate_embedding_with_metadata = orig_evidence_generate
        embeddings_module._sentence_transformer_embedding = orig_st_embed
        embeddings_module._gemini_embedding = orig_gemini_embed
        pipeline_stage_runner.retrieve_evidence_bundle = orig_retrieve_bundle
        shortlist_selection.assess_requirement_occurrences = orig_assess


def _evaluate_factual_support_regressions(
    manifest_rows: list[dict[str, Any]],
    jobs_by_id: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    checked_requirements = 0
    regressions: list[dict[str, Any]] = []
    rows_by_id = {
        str(row.get("canonical_job_identity") or row.get("job_url") or ""): row
        for row in manifest_rows
    }
    for identity, job_spec in jobs_by_id.items():
        row = rows_by_id.get(identity) or {}
        forbidden = {
            str(req).strip().casefold()
            for req in list(job_spec.get("forbidden_supported_requirements") or [])
            if str(req).strip()
        }
        if not forbidden:
            continue
        states = list((row.get("coverage") or {}).get("states") or [])
        state_by_req = {
            str(item.get("source_requirement_id") or "").strip().casefold(): item
            for item in states
            if isinstance(item, dict)
        }
        for req_id in sorted(forbidden):
            checked_requirements += 1
            observed = state_by_req.get(req_id) or {}
            state_code = str(observed.get("state") or "missing")
            # A missing occurrence is not proof that the negative control passed.
            if state_code not in {"P", "E", "U"}:
                regressions.append(
                    {
                        "job_id": identity,
                        "source_requirement_id": req_id,
                        "observed_state": state_code,
                        "evidence_ids": list(observed.get("evidence_ids") or []),
                    }
                )
    return {
        "regression_count": len(regressions),
        "checked_requirements": checked_requirements,
        "regressions": regressions,
    }


def _cache_hit_rate(fresh: int, reused: int) -> float | None:
    total = fresh + reused
    if total <= 0:
        return None
    return round(reused / total, 4)


def _measure_synchronous_batching(texts: list[str], model: Any, *, provider_source: str) -> dict[str, Any]:
    """Compare singleton and one-shot encode calls without adding a production batch path."""
    if not texts:
        return {"available": False, "reason": "no_fixture_inputs"}
    single_vectors: list[list[float]] = []
    single_started = time.perf_counter()
    single_calls = 0
    for text in texts:
        result = model.encode(
            [text], convert_to_numpy=True, normalize_embeddings=False, show_progress_bar=False
        )
        single_calls += 1
        row = result[0]
        single_vectors.append([float(value) for value in (row.tolist() if hasattr(row, "tolist") else row)])
    single_ms = round((time.perf_counter() - single_started) * 1000.0, 3)

    batch_started = time.perf_counter()
    batch_result = model.encode(
        texts, convert_to_numpy=True, normalize_embeddings=False, show_progress_bar=False
    )
    batch_ms = round((time.perf_counter() - batch_started) * 1000.0, 3)
    batch_vectors = [
        [float(value) for value in (row.tolist() if hasattr(row, "tolist") else row)]
        for row in batch_result
    ]
    association_valid = len(batch_vectors) == len(texts)
    vectors_match = association_valid and all(
        len(single) == len(batch)
        and all(abs(left - right) <= 1e-6 for left, right in zip(single, batch, strict=True))
        for single, batch in zip(single_vectors, batch_vectors, strict=True)
    )
    return {
        "available": True,
        "provider_source": provider_source,
        "fixture_input_count": len(texts),
        "single_input": {"encode_calls": single_calls, "latency_ms": single_ms},
        "batched": {"encode_calls": 1, "latency_ms": batch_ms},
        "response_cardinality_valid": association_valid,
        "vectors_match_single_input": vectors_match,
        "adopted": False,
        "adoption_basis": "measurement only; no representative real-backend comparison was available",
    }


def _profile_retrieval_hot_paths(fixture: dict[str, Any], *, iterations: int = 20) -> dict[str, Any]:
    """Collect small descriptive timings; these are not production performance gates."""
    from fitcv.evidence import _cosine_similarity
    from fitcv.ranking import _normalize_text

    sample = "Senior platform engineer; Kubernetes, cloud reliability, and incident response."
    lhs = [0.1] * DIMENSION
    rhs = [0.2] * DIMENSION
    rows = [
        {"job_url": f"profile://job/{index}", "title": f"Engineer {index}", "score": 1.0 / (index + 1)}
        for index in range(40)
    ]
    started = time.perf_counter()
    for _ in range(iterations * 100):
        _normalize_text(sample)
    normalization_ms = (time.perf_counter() - started) * 1000.0
    started = time.perf_counter()
    for _ in range(iterations * 100):
        _cosine_similarity(lhs, rhs)
    cosine_ms = (time.perf_counter() - started) * 1000.0
    started = time.perf_counter()
    for _ in range(iterations):
        shortlist_selection.select_requirement_aware_jobs(rows, capacity=8)
    pareto_ms = (time.perf_counter() - started) * 1000.0
    conn = sqlite3.connect(":memory:")
    try:
        started = time.perf_counter()
        embeddings_module._ensure_sqlite_embedding_tables(conn)
        schema_cold_ms = (time.perf_counter() - started) * 1000.0
        started = time.perf_counter()
        for _ in range(iterations):
            embeddings_module._ensure_sqlite_embedding_tables(conn)
        schema_repeat_ms = (time.perf_counter() - started) * 1000.0
    finally:
        conn.close()
    return {
        "label": "controlled_microprofile_descriptive_only",
        "iterations": iterations,
        "normalization": {"calls": iterations * 100, "elapsed_ms": round(normalization_ms, 3)},
        "exact_cosine": {"calls": iterations * 100, "dimension": DIMENSION, "elapsed_ms": round(cosine_ms, 3)},
        "pareto_admission": {"calls": iterations, "pool_size": len(rows), "elapsed_ms": round(pareto_ms, 3)},
        "sqlite_schema_and_cleanup": {
            "connection": "in_memory_controlled",
            "cold_call_count": 1,
            "cold_elapsed_ms": round(schema_cold_ms, 3),
            "repeat_call_count": iterations,
            "repeat_elapsed_ms": round(schema_repeat_ms, 3),
        },
        "representative_database_profile_available": False,
        "production_algorithm_changes": "none; controlled timings do not justify changing exact cosine, SQLite, or admission semantics",
        "fixture_job_count": len(fixture["jobs"]),
    }


@contextlib.contextmanager
def _isolated_candidate_cache() -> Iterator[None]:
    with evidence_module._CANDIDATE_EMBEDDING_CACHE_LOCK:
        saved = dict(evidence_module._CANDIDATE_EMBEDDING_CACHE)
        evidence_module._CANDIDATE_EMBEDDING_CACHE.clear()
    try:
        yield
    finally:
        with evidence_module._CANDIDATE_EMBEDDING_CACHE_LOCK:
            evidence_module._CANDIDATE_EMBEDDING_CACHE.clear()
            evidence_module._CANDIDATE_EMBEDDING_CACHE.update(saved)


def _retrieval_measurements(telemetry: Mapping[str, Any], runtimes: list[dict[str, Any]]) -> dict[str, Any]:
    """Use the same measurements for proof and CV retrieval, with independent runtime scopes."""
    def count(key: str) -> int:
        return sum(int(state.get(key) or 0) for state in runtimes)

    candidate_fresh = count("candidate_embedding_fresh_count")
    candidate_reused = count("candidate_embedding_reused_count")
    job_fresh = count("job_embedding_fresh_count")
    job_reused = count("job_embedding_reused_count")
    token_total = int(telemetry["local_token_count_calls"]) + int(telemetry["remote_token_count_calls"])
    return {
        # Loader invocations include warm cache lookups, not just model loads.
        "model_loader_latency_ms": round(float(telemetry["model_load_ms"]), 3),
        "inference_latency_ms": round(float(telemetry["provider_inference_ms"]), 3),
        "time_to_first_job_retrieval_ms": telemetry["first_job_retrieval_ms"],
        "token_count_calls": {
            "local": int(telemetry["local_token_count_calls"]),
            "remote": int(telemetry["remote_token_count_calls"]),
            "total": token_total,
            "prepare_input_calls": int(telemetry["prepare_input_calls"]),
        },
        "embedding_calls": {
            "generate_with_metadata": int(telemetry["generate_embedding_calls"]),
            "provider_encode_or_api": int(telemetry["provider_embedding_calls"]),
            "model_loader_calls": int(telemetry["model_load_calls"]),
        },
        "cache_reuse": {
            "candidate_embedding_fresh": candidate_fresh,
            "candidate_embedding_reused": candidate_reused,
            "candidate_cache_hit_rate": _cache_hit_rate(candidate_fresh, candidate_reused),
            "job_embedding_fresh": job_fresh,
            "job_embedding_reused": job_reused,
            "job_cache_hit_rate": _cache_hit_rate(job_fresh, job_reused),
        },
        "semantic_alignment_summary": {
            "requested_jobs": int(telemetry["semantic_requested_jobs"]),
            "enabled_jobs": int(telemetry["semantic_enabled_jobs"]),
            "disabled_jobs": int(telemetry["semantic_disabled_jobs"]),
            "intentionally_deferred_jobs": int(telemetry["semantic_deferred_jobs"]),
            "refreshable_degradation_jobs": int(telemetry["semantic_refreshable_degradation_jobs"]),
            "execution_modes": sorted(telemetry["execution_modes"]),
            "disabled_reasons": sorted(telemetry["disabled_reasons"]),
            "backend_failed": any(state.get("semantic_backend_failed") for state in runtimes),
            "backend_failure_count": count("semantic_backend_failure_count"),
            "item_rejection_count": count("semantic_item_rejection_count"),
            "input_rejection_count": count("semantic_input_rejection_count"),
        },
    }


def _coverage_signature(manifest_rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Compare all assessed occurrences (not only the jobs that were admitted)."""
    rows = sorted([
        {
            "job_id": str(row.get("canonical_job_identity") or row.get("job_url") or ""),
            "states": sorted((row.get("coverage") or {}).get("states") or [], key=lambda item: str(item.get("occurrence_id") or "")),
        }
        for row in manifest_rows
    ], key=lambda row: row["job_id"])
    payload = json.dumps(rows, separators=(",", ":"), sort_keys=True, ensure_ascii=False).encode("utf-8")
    return {
        "job_count": len(rows),
        "occurrence_count": sum(len(row["states"]) for row in rows),
        "fingerprint": hashlib.sha256(payload).hexdigest(),
    }


def _run_shortlisting_condition(
    *,
    condition_name: str,
    fixture: dict[str, Any],
    config: dict[str, Any],
    model_loader: Callable[[str, str | None], Any],
    embed_error: Exception | None,
    progress: ProgressReporter | None,
) -> dict[str, Any]:
    if progress is not None:
        progress.emit(condition_name, f"starting proof: {condition_name}", force=True)

    profile = dict(fixture["profile"])
    jobs = [dict(job) for job in fixture["jobs"]]
    jobs_by_id = {str(job["canonical_job_identity"]): job for job in jobs}
    capacity = int(fixture["admission_capacity"])
    state: dict[str, Any] = {}
    noop_store = SimpleNamespace(
        store_shortlist=lambda rows, cfg: None,
        store_shortlist_admission_ledger=lambda rows, diagnostics, run_id, cfg: None,
    )
    stage_adapter = _StageProgressAdapter(progress, condition_name)

    stage_started = time.perf_counter()
    with _instrument_retrieval_run(
        stage_started=stage_started,
        total_jobs=len(jobs),
        phase=condition_name,
        progress=progress,
        model_loader=model_loader,
        embed_error=embed_error,
    ) as telemetry:
        admitted, _, _, _ = pipeline_stage_runner._execute_requirement_aware_shortlist_stage(
            run_id=f"bench-{condition_name}",
            state=state,
            profile=profile,
            passed_jobs=jobs,
            config=config,
            reporter=stage_adapter,
            pipeline_store=noop_store,
            persist=True,
            capacity=capacity,
        )
    end_to_end_ms = round((time.perf_counter() - stage_started) * 1000.0, 3)

    admitted_ids = [str(row.get("canonical_job_identity") or row.get("job_url") or "") for row in admitted]
    strong_fit_ids = {str(job["canonical_job_identity"]) for job in jobs if job.get("strong_fit")}
    strong_fit_admitted = sum(1 for job_id in admitted_ids if job_id in strong_fit_ids)
    strong_fit_total = len(strong_fit_ids)
    manifest_rows = list((state.get("shortlist_admission_manifest") or {}).get("rows") or [])
    return {
        "condition": condition_name,
        "end_to_end_latency_ms": end_to_end_ms,
        **_retrieval_measurements(telemetry, [state.get("_semantic_runtime_state") or {}]),
        "time_to_first_assessment_ms": telemetry["first_assessment_ms"],
        "retrieval_and_admission": {
            "evaluation_pool_size": len(jobs),
            "admission_capacity": capacity,
            "admitted_count": len(admitted_ids),
            "admitted_job_ids": admitted_ids,
            "strong_fit_total": strong_fit_total,
            "strong_fit_admitted_count": strong_fit_admitted,
            "strong_fit_recall": round(strong_fit_admitted / strong_fit_total, 4) if strong_fit_total else None,
        },
        "coverage_signature": _coverage_signature(manifest_rows),
        "factual_support_regressions": _evaluate_factual_support_regressions(manifest_rows, jobs_by_id),
    }


def run_shortlisting_benchmark(*, progress: ProgressReporter | None = None) -> dict[str, Any]:
    """Verify active deterministic Stage 5, with a controlled provider if unexpectedly called."""
    fixture = build_shortlisting_fixture()
    config = _shortlist_config()
    model = _ControlledSemanticModel()

    def loader(_model_name: str, _revision: str | None) -> Any:
        return model

    # No local-model availability probe or cache warming is necessary for proof.
    # The second run repeats the same stage, not a purported warm embedding run.
    with _isolated_candidate_cache():
        reports = {}
        for name, error in (
            ("semantic_configured", None),
            ("repeat_run", None),
            ("simulated_provider_unavailable", RuntimeError("simulated provider unavailable")),
        ):
            reports[name] = _run_shortlisting_condition(
                condition_name=name, fixture=fixture, config=config, model_loader=loader,
                embed_error=error, progress=progress,
            )
    baseline = reports["semantic_configured"]
    return {
        "label": "bounded_deterministic_shortlisting_verification",
        "execution_mode": SHORTLIST_PROOF_RETRIEVAL_MODE,
        "provider_dependency": SHORTLIST_SEMANTIC_DEFERRED_REASON,
        "fixture": {
            "fixture_id": fixture["fixture_id"],
            "non_sensitive": bool(fixture["non_sensitive"]),
            "job_count": len(fixture["jobs"]),
            "strong_fit_count": sum(1 for job in fixture["jobs"] if job.get("strong_fit")),
            "trap_count": sum(1 for job in fixture["jobs"] if "trap" in str(job.get("case_kind") or "")),
            "negative_control_count": sum(1 for job in fixture["jobs"] if job.get("case_kind") == "negative_control"),
            "admission_capacity": fixture["admission_capacity"],
        },
        "conditions": reports,
        "provider_invariance_summary": {
            "identical_admissions": all(
                report["retrieval_and_admission"]["admitted_job_ids"] == baseline["retrieval_and_admission"]["admitted_job_ids"]
                for report in reports.values()
            ),
            "identical_coverage": all(report["coverage_signature"] == baseline["coverage_signature"] for report in reports.values()),
        },
        "incremental_assessment_measurement": {
            "first_assessment_latency_ms": baseline["time_to_first_assessment_ms"],
            "full_shortlisting_latency_ms": baseline["end_to_end_latency_ms"],
            "scheduler_transition_experiment": "not_run",
            "execution_policy": "full_barrier_retained; controlled fixture does not establish a representative benefit for incremental scheduling",
        },
    }


def _run_cv_retrieval_condition(
    *,
    condition_name: str,
    profile: dict[str, Any],
    evidence_projection: dict[str, Any],
    jobs: list[dict[str, Any]],
    config: dict[str, Any],
    model_loader: Callable[[str, str | None], Any] | None,
    embed_error: Exception | None,
    progress: ProgressReporter | None,
) -> dict[str, Any]:
    if progress is not None:
        progress.emit(condition_name, f"starting CV evidence retrieval: {condition_name}", force=True)
    runtimes = []
    results = []
    started = time.perf_counter()
    with _instrument_retrieval_run(
        stage_started=started, total_jobs=len(jobs), phase=condition_name,
        progress=progress, model_loader=model_loader, embed_error=embed_error,
    ) as telemetry:
        for job in jobs:
            # CV retrieves each job in its own runtime; only the candidate cache is shared.
            # No Stage 5 provider cache or `_shortlist_assessment` mode is injected.
            runtime = evidence_module._semantic_runtime_state()
            runtimes.append(runtime)
            bundle = pipeline_stage_runner.retrieve_evidence_bundle(
                profile, job, top_k=3, config=config, evidence_projection=evidence_projection,
                runtime_state=runtime,
            )
            alignment = bundle.get("semantic_alignment") or {}
            results.append({
                "job_id": str(job["canonical_job_identity"]),
                "selected_evidence_ids": [str(item.get("evidence_id") or "") for item in bundle.get("selected_evidence") or []],
                "semantic_enabled": bool(alignment.get("enabled")),
                "disabled_reason": alignment.get("disabled_reason"),
                "lexical_fallback_channels": list(alignment.get("lexical_fallback_channels") or []),
                "refreshable_degradation": bool(alignment.get("refreshable_degradation")),
            })
    return {
        "condition": condition_name,
        "end_to_end_latency_ms": round((time.perf_counter() - started) * 1000.0, 3),
        **_retrieval_measurements(telemetry, runtimes),
        "job_results": results,
    }


def run_cv_retrieval_benchmark(
    *,
    provider_mode: str,
    simulated_step_delay_ms: float = 0.0,
    progress: ProgressReporter | None = None,
    real_model_probe: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Measure the actual CV evidence retrieval kernel, not CV generation or Stage 5."""
    fixture = build_shortlisting_fixture()
    profile = dict(fixture["profile"])
    jobs = [dict(job) for job in fixture["jobs"] if job.get("strong_fit")]
    projection = evidence_module.build_evidence_projection(profile)
    config = _shortlist_config()
    real_model_available = bool((real_model_probe or {}).get("available"))
    use_controlled = provider_mode == "controlled" or (provider_mode == "auto" and not real_model_available)
    if use_controlled:
        provider_source = "controlled_deterministic_semantic"
        controlled_model = _ControlledSemanticModel(step_delay_ms=simulated_step_delay_ms)
        available_loader: Callable[[str, str | None], Any] | None = lambda _m, _r: controlled_model
    else:
        provider_source = "sentence_transformers_local"
        available_loader = None

    def condition(
        name: str, *, error: Exception | None = None,
        loader: Callable[[str, str | None], Any] | None = available_loader,
    ) -> dict[str, Any]:
        return _run_cv_retrieval_condition(
            condition_name=name, profile=profile, evidence_projection=projection, jobs=jobs,
            config=config, model_loader=loader, embed_error=error, progress=progress,
        )

    def clear_model_cache() -> None:
        if hasattr(embeddings_module._load_sentence_transformer_model, "cache_clear"):
            embeddings_module._load_sentence_transformer_model.cache_clear()

    try:
        with _isolated_candidate_cache():
            clear_model_cache()
            cold = condition("provider_available_cold")
            warm = condition("provider_available_warm")
        with _isolated_candidate_cache():
            clear_model_cache()
            # The fault injection must work even when no real model is installed.
            unavailable_loader = available_loader or (lambda _m, _r: _ControlledSemanticModel())
            unavailable = condition("provider_unavailable", error=RuntimeError("simulated provider unavailable"), loader=unavailable_loader)
        try:
            batch_model = available_loader(MODEL, REVISION) if available_loader is not None else embeddings_module._load_sentence_transformer_model(MODEL, REVISION)
            batching = _measure_synchronous_batching([build_job_summary_text(job) for job in jobs], batch_model, provider_source=provider_source)
        except Exception as exc:
            batching = {
                "available": False,
                "reason": "local_model_unavailable" if provider_source == "sentence_transformers_local" else "controlled_batch_measurement_failed",
                "failure_type": type(exc).__name__,
                "adopted": False,
            }
        hot_path_profile = _profile_retrieval_hot_paths(fixture)
    finally:
        clear_model_cache()

    return {
        "label": "bounded_downstream_cv_evidence_retrieval_verification",
        "scope": "sequential CV retrieval kernel on known strong-fit fixture jobs; not full CV generation or scheduler latency",
        "fixture": {"fixture_id": fixture["fixture_id"], "non_sensitive": True, "job_count": len(jobs)},
        "provider_source": provider_source,
        "real_model_unavailable_reason": None if real_model_available else (real_model_probe or {}).get("failure_reason"),
        "conditions": {"provider_available_cold": cold, "provider_available_warm": warm, "provider_unavailable": unavailable},
        "cold_vs_warm_summary": {
            "end_to_end_latency_delta_ms": round(warm["end_to_end_latency_ms"] - cold["end_to_end_latency_ms"], 3),
            "provider_embedding_call_delta": warm["embedding_calls"]["provider_encode_or_api"] - cold["embedding_calls"]["provider_encode_or_api"],
            "token_count_call_delta": warm["token_count_calls"]["total"] - cold["token_count_calls"]["total"],
            "warm_candidate_cache_reused": warm["cache_reuse"]["candidate_embedding_reused"],
        },
        "isolated_microbenchmarks": {
            "label": "standalone measurements outside active proof and CV retrieval timings",
            "synchronous_batching_measurement": batching,
            "retrieval_hot_path_profile": hot_path_profile,
        },
    }


def _probe_local_model() -> dict[str, Any]:
    """Check whether the configured local sentence-transformers model is loadable."""
    try:
        embeddings_module._load_sentence_transformer_model(MODEL, REVISION)
        return {"available": True, "failure_reason": None}
    except Exception as exc:
        return {
            "available": False,
            "failure_type": type(exc).__name__,
            "failure_reason": "local_model_unavailable",
        }


def run_benchmark(
    *,
    mode: str = "all",
    provider_mode: str = "auto",
    progress_interval_seconds: float = 0.25,
    simulated_step_delay_ms: float = 0.0,
    strict_real_model: bool = False,
    progress_stream: TextIO | None = None,
) -> dict[str, Any]:
    """Run proof-only Shortlisting, downstream semantic retrieval, and/or synthetic smoke."""
    progress = ProgressReporter(
        stream=progress_stream,
        min_interval_seconds=progress_interval_seconds,
    )
    progress.emit("startup", f"starting benchmark mode={mode} provider_mode={provider_mode}", force=True)

    synthetic_report: dict[str, Any] | None = None
    real_model_probe: dict[str, Any] | None = None
    if mode == "shortlist":
        # No model probe or semantic microbenchmarks in a proof-only run.
        pass
    elif provider_mode == "controlled":
        synthetic_report = {
            "label": "synthetic_model_smoke_test",
            "available": False,
            "failure_reason": "skipped_in_controlled_mode",
        }
        real_model_probe = synthetic_report
    elif mode in {"all", "synthetic"}:
        synthetic_report = run_baseline(
            progress=progress,
            allow_unavailable=not strict_real_model,
        )
        real_model_probe = synthetic_report
    elif provider_mode in {"auto", "real"}:
        progress.emit("probe_local_model", "probing local sentence-transformers model", force=True)
        real_model_probe = _probe_local_model()
        if strict_real_model and not real_model_probe.get("available"):
            raise RuntimeError(f"Real local model unavailable: {real_model_probe.get('failure_type')}")

    shortlist_report: dict[str, Any] | None = None
    if mode in {"all", "shortlist"}:
        shortlist_report = run_shortlisting_benchmark(progress=progress)
    cv_report = None
    if mode in {"all", "cv"}:
        cv_report = run_cv_retrieval_benchmark(
            provider_mode=provider_mode, simulated_step_delay_ms=simulated_step_delay_ms,
            progress=progress, real_model_probe=real_model_probe,
        )

    progress.emit("complete", "benchmark finished", force=True)
    report: dict[str, Any] = {
        "schema_version": "semantic_embedding_retrieval_benchmark_v3",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "runtime": {
            "python": platform.python_version(),
            "platform": platform.platform(),
            "hf_hub_offline": os.environ.get("HF_HUB_OFFLINE"),
            "mode": mode,
            "provider_mode": provider_mode,
        },
        "progress_emitted_lines": progress.emitted_count,
        "interpretation": (
            "Descriptive change-verification evidence only. Results inform optimization and configuration "
            "decisions and do not establish a runtime gate or universal score threshold."
        ),
    }
    if mode in {"all", "synthetic"} and synthetic_report is not None:
        report["synthetic_model_smoke"] = synthetic_report
    if shortlist_report is not None:
        report["shortlisting_active_path"] = shortlist_report
    if cv_report is not None:
        report["downstream_cv_retrieval"] = cv_report
    return report


def run_benchmark_subprocess(
    extra_args: list[str] | None = None,
    *,
    on_progress: Callable[[str], None] | None = None,
    timeout_seconds: float = 60.0,
) -> dict[str, Any]:
    """Launch this benchmark in a subprocess while streaming stderr progress before exit."""
    command = [sys.executable, str(Path(__file__).resolve()), *(extra_args or [])]
    env = {**os.environ, "PYTHONUNBUFFERED": "1"}
    proc = subprocess.Popen(
        command,
        cwd=str(REPO_ROOT),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        bufsize=1,
        env=env,
    )
    stdout_lines: list[str] = []
    stderr_lines: list[str] = []
    observed_before_exit = 0

    def _read_stdout() -> None:
        assert proc.stdout is not None
        stdout_lines.extend(proc.stdout)

    def _read_stderr() -> None:
        nonlocal observed_before_exit
        assert proc.stderr is not None
        for raw_line in proc.stderr:
            line = raw_line.rstrip("\r\n")
            stderr_lines.append(line)
            if proc.poll() is None and "[benchmark-progress]" in line:
                observed_before_exit += 1
            if on_progress is not None:
                on_progress(line)

    stdout_thread = threading.Thread(target=_read_stdout, daemon=True)
    stderr_thread = threading.Thread(target=_read_stderr, daemon=True)
    stdout_thread.start()
    stderr_thread.start()
    try:
        proc.wait(timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        stdout_thread.join(timeout=5.0)
        stderr_thread.join(timeout=5.0)
        raise
    stdout_thread.join(timeout=5.0)
    stderr_thread.join(timeout=5.0)
    stdout_text = "".join(stdout_lines)
    parsed_stdout = json.loads(stdout_text) if proc.returncode == 0 and stdout_text.strip() else None
    return {
        "returncode": proc.returncode,
        "report": parsed_stdout,
        "stdout": stdout_text,
        "stderr_lines": stderr_lines,
        "progress_lines_observed_before_exit": observed_before_exit,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="Optional path for the JSON report.")
    parser.add_argument(
        "--mode",
        choices=("all", "synthetic", "shortlist", "cv"),
        default="all",
        help="Run synthetic smoke, deterministic Shortlisting proof, downstream CV semantic retrieval, or all three.",
    )
    parser.add_argument(
        "--provider-mode",
        choices=("auto", "real", "controlled"),
        default="auto",
        help="For semantic modes only: use local MiniLM when available, force local MiniLM, or use controlled vectors.",
    )
    parser.add_argument(
        "--progress-interval-seconds",
        type=float,
        default=0.25,
        help="Minimum interval in seconds between throttled progress lines on stderr.",
    )
    parser.add_argument(
        "--simulated-step-delay-ms",
        type=float,
        default=0.0,
        help="Optional per-encode delay in controlled mode to verify streaming progress.",
    )
    parser.add_argument(
        "--strict-real-model",
        action="store_true",
        help="Fail if the real local model is unavailable in semantic modes; not applicable to proof-only Shortlisting.",
    )
    args = parser.parse_args()
    report = run_benchmark(
        mode=args.mode,
        provider_mode=args.provider_mode,
        progress_interval_seconds=args.progress_interval_seconds,
        simulated_step_delay_ms=args.simulated_step_delay_ms,
        strict_real_model=args.strict_real_model,
    )
    encoded = json.dumps(report, indent=2, ensure_ascii=False) + "\n"
    if args.output:
        output_path = args.output if args.output.is_absolute() else REPO_ROOT / args.output
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(encoded, encoding="utf-8")
    print(encoded, end="", flush=True)


if __name__ == "__main__":
    main()
