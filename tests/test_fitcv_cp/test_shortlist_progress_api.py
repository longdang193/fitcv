from unittest.mock import MagicMock

from fastapi.testclient import TestClient


def test_run_events_exposes_gemini_shortlist_progress_while_first_job_is_blocked(monkeypatch, tmp_path) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import nullcontext
    from threading import Event

    from fitcv import evidence, pipeline_stage_runner, shortlist_progress
    from fitcv_cp import sqlite_store
    from fitcv_cp.app import create_app
    from fitcv_cp.backend_runtime import set_backend_runtime
    from fitcv_cp.reporter import PipelineReporter

    db = tmp_path / "fitcv.sqlite3"
    monkeypatch.setenv("FITCV_CP_INLINE_EXECUTION", "1")
    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(db))
    set_backend_runtime(None)
    sqlite_store.initialize_control_plane_database(db, tmp_path / "missing-profile.yaml")
    app = create_app(redis_url="redis://localhost:6379/0")
    run_id = "run-shortlist-progress"
    monkeypatch.setattr("fitcv_cp.app.sqlite_store_module.run_exists", lambda _run_id: True)
    monkeypatch.setattr(shortlist_progress, "HEARTBEAT_SECONDS", 0.02)
    monkeypatch.setattr("fitcv_cp.reporter.configured_process_event_delivery_sinks", lambda: ())
    provider_entered = Event()
    release_provider = Event()
    waiting_event_persisted = Event()

    class TestReporter(PipelineReporter):
        def emit(self, stage, level, message, payload=None):
            super().emit(stage, level, message, payload)
            if stage == "shortlist_progress" and (payload or {}).get("waiting_on_embedding"):
                waiting_event_persisted.set()

    def fake_gemini(_text, config, *, model_name):
        provider_entered.set()
        assert release_provider.wait(timeout=5)
        return {
            "backend_id": "google_gemini",
            "contract_fingerprint": evidence.build_embedding_contract_fingerprint(
                config, configured_model=model_name
            )["fingerprint"],
            "embedding": [0.2] * 768,
        }

    def retrieve(_profile, _job, _top_k, *, config, runtime_state, **_kwargs):
        evidence._embed_text_cached(
            "PRIVATE_RETRIEVAL_TEXT", config=config, model_name="gemini-embedding-001",
            runtime_state=evidence._semantic_job_runtime_state(runtime_state), cache_namespace="job",
        )
        return {
            "assessment_candidates": [],
            "semantic_alignment": {"requested_enabled": True, "lexical_fallback_channels": ["domain_alignment"]},
        }

    monkeypatch.setattr(evidence, "generate_embedding_with_metadata", fake_gemini)
    monkeypatch.setattr(pipeline_stage_runner, "retrieve_evidence_bundle", retrieve)
    config = {
        "pipeline": {"shortlist_strategy": "core_pareto_evidence_v1"},
        "evidence_retrieval": {"semantic_alignment": {
            "enabled": True, "embedding_backend": "google_gemini", "model": "gemini-embedding-001",
        }},
    }
    jobs = [{"job_url": f"https://example.test/jobs/{i}", "required_skills": ["Python"]} for i in range(2)]

    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(
            pipeline_stage_runner.execute_shortlist_stage,
            run_id=run_id, state={}, profile={}, passed_jobs=jobs, config=config, vector_top_n=2,
            reporter=TestReporter(run_id), pipeline_store=MagicMock(), observe_span=lambda *a, **k: nullcontext(),
            set_span_attributes=lambda _attrs: None, run_vector_search=MagicMock(),
            materialize_scoring_shortlist=MagicMock(), unique_job_urls=MagicMock(),
            raw_shortlist_anomaly_urls=MagicMock(),
        )
        try:
            assert provider_entered.wait(timeout=3)
            assert waiting_event_persisted.wait(timeout=3)
            assert not future.done()
            response = TestClient(app).get(f"/runs/{run_id}/events")
            assert response.status_code == 200
            live = response.json()["data"]
            assert any(row["operation"] == "shortlist_started" for row in live)
            heartbeat = next(row for row in live if row["operation"] == "shortlist_progress" and row["payload"]["waiting_on_embedding"])
            assert "waiting on Gemini" in heartbeat["message"]
            assert heartbeat["payload"]["processed_jobs"] == 0
            assert heartbeat["payload"]["total_jobs"] == 2
        finally:
            release_provider.set()
        future.result(timeout=5)

    events = TestClient(app).get(f"/runs/{run_id}/events").json()["data"]
    final = next(row for row in events if row["operation"] == "shortlist_progress" and row["payload"]["phase"] == "final_snapshot")
    assert final["payload"]["processed_jobs"] == 2
    assert (final["payload"]["fresh_embeddings"], final["payload"]["reused_embeddings"]) == (1, 1)
    assert sum(row["operation"] == "shortlist_lexical_fallback" for row in events) == 1
    assert "PRIVATE_RETRIEVAL_TEXT" not in repr(events)
