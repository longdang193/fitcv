"""Run a compact, local-only semantic retrieval baseline for MiniLM."""

from __future__ import annotations

import argparse
import json
import math
import os
import platform
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "src"))
os.environ.setdefault("HF_HUB_OFFLINE", "1")

from fitcv.embeddings import (  # noqa: E402
    DEFAULT_SENTENCE_TRANSFORMERS_MODEL,
    DEFAULT_SENTENCE_TRANSFORMERS_REVISION,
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


def cosine_similarity(left: list[float], right: list[float]) -> float:
    dot = sum(a * b for a, b in zip(left, right, strict=True))
    left_norm = math.sqrt(sum(value * value for value in left))
    right_norm = math.sqrt(sum(value * value for value in right))
    return dot / (left_norm * right_norm)


def embed(text: str, observations: list[float]) -> list[float]:
    started = time.perf_counter()
    result = generate_embedding_with_metadata(text, CONFIG)
    observations.append((time.perf_counter() - started) * 1000)
    vector = result.get("embedding")
    if not result.get("available") or not isinstance(vector, list) or len(vector) != DIMENSION:
        raise RuntimeError(
            "Offline embedding unavailable: "
            + str(result.get("failure_reason") or "invalid_vector")
        )
    if result.get("backend_id") != "sentence_transformers":
        raise RuntimeError("The baseline did not use the requested local embedding backend.")
    return [float(value) for value in vector]


def run_baseline() -> dict[str, Any]:
    os.environ["HF_HUB_OFFLINE"] = "1"
    latencies_ms: list[float] = []
    results: list[dict[str, Any]] = []
    all_texts = {
        text
        for case in CASES
        for text in [case["query"], *(candidate[1] for candidate in case["candidates"])]
    }
    vectors = {text: embed(text, latencies_ms) for text in sorted(all_texts)}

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
    p95_index = max(0, math.ceil(len(latencies_ms) * 0.95) - 1)
    ordered_latencies = sorted(latencies_ms)
    return {
        "schema_version": "semantic_embedding_retrieval_baseline_v1",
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
        "metrics": {
            "query_count": denominator,
            "recall_at_1": round(sum(item["expected_rank"] <= 1 for item in results) / denominator, 4),
            "recall_at_3": round(sum(item["expected_rank"] <= 3 for item in results) / denominator, 4),
            "false_top_1_matches": sum(item["expected_rank"] != 1 for item in results),
            "german_to_english_expected_rank": next(
                item["expected_rank"] for item in results if item["id"] == "german_to_english_ml"
            ),
            "embedding_latency_ms": {
                "mean": round(sum(latencies_ms) / len(latencies_ms), 3),
                "p95": round(ordered_latencies[p95_index], 3),
                "total": round(sum(latencies_ms), 3),
            },
        },
        "cases": results,
        "interpretation": (
            "Synthetic retrieval baseline only. Similarity prioritizes evidence; it does not prove "
            "duration, production context, qualification, or factual support."
        ),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="Optional path for the JSON report.")
    args = parser.parse_args()
    report = run_baseline()
    encoded = json.dumps(report, indent=2, ensure_ascii=False) + "\n"
    if args.output:
        output_path = args.output if args.output.is_absolute() else REPO_ROOT / args.output
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(encoded, encoding="utf-8")
    print(encoded, end="")


if __name__ == "__main__":
    main()
