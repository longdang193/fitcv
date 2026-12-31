import pytest

from fitcv.contracts import build_stage_6_to_7_handoff, deserialize_stage_6_to_7_handoff
from fitcv import pipeline_stage_runner


def test_ranking_preparation_checks_cancellation_between_jobs(monkeypatch) -> None:

    calls = 0

    def cancellation_check() -> bool:
        nonlocal calls
        calls += 1
        return calls == 2

    try:
        pipeline_stage_runner.execute_ranking_stage(
            run_id="run-ranking-cancel-preparation",
            state={},
            shortlist=[{"job_url": "https://example.test/one"}],
            candidate_summary="candidate",
            profile={"skills": ["Python"]},
            config={"pipeline": {"ai_score_top_n": 1}, "semantic_policy": {}},
            final_top_n=1,
            reporter=None,
            pipeline_store=None,
            cancellation_check=cancellation_check,
            cancellation_error_cls=RuntimeError,
            ranking_ai_score_reuse_index={},
            build_ai_score_input_fingerprint=lambda *args, **kwargs: {},
            extract_job_url=lambda job: job["job_url"],
            run_ai_scoring=lambda *args, **kwargs: [],
            build_ranking_features=lambda *args, **kwargs: [],
            rank_jobs=lambda *args, **kwargs: [],
            evidence_projection={"items": []},
            resolve_llm_routing_callback=lambda *args, **kwargs: None,
        )
    except RuntimeError as exc:
        assert str(exc) == "Cancelled during AI scoring preparation"
    else:
        raise AssertionError("ranking preparation ignored cancellation between jobs")


def test_ranking_stage_does_not_apply_a_fixed_evidence_count_limit(monkeypatch) -> None:

    observed: dict = {}

    class SelectionReached(Exception):
        pass

    def select(_pool, _job, *, limit, max_characters, semantic_policy=None, character_cost=None):
        observed["limit"] = limit
        observed["budget"] = max_characters
        raise SelectionReached

    monkeypatch.setattr("fitcv.ai_score.select_ranking_evidence", select)
    try:
        pipeline_stage_runner.execute_ranking_stage(
            run_id="run-ranking-bounded-evidence",
            state={},
            shortlist=[{"job_url": "https://example.test/one"}],
            candidate_summary="candidate",
            profile={"skills": ["Python"]},
            config={"pipeline": {"ai_score_top_n": 1}},
            final_top_n=1,
            reporter=None,
            pipeline_store=None,
            cancellation_check=lambda: False,
            cancellation_error_cls=RuntimeError,
            ranking_ai_score_reuse_index={},
            build_ai_score_input_fingerprint=lambda *args, **kwargs: {},
            extract_job_url=lambda job: job["job_url"],
            run_ai_scoring=lambda *args, **kwargs: [],
            build_ranking_features=lambda *args, **kwargs: [],
            rank_jobs=lambda *args, **kwargs: [],
            evidence_projection={"items": []},
            resolve_llm_routing_callback=lambda *args, **kwargs: None,
        )
    except SelectionReached:
        pass
    else:
        raise AssertionError("ranking stage did not reach evidence selection")

    assert observed["limit"] is None
    assert observed["budget"] > 0


def test_ranking_evidence_receives_current_shortlist_requirement_assessments() -> None:
    evidence = [{"evidence_id": "ev-1", "support_state": "unverified"}]
    coverage = {
        "states": [
            {"occurrence_id": "req-s", "source_wording": "Python", "state": "S", "evidence_ids": ["ev-1"]},
            {"occurrence_id": "req-p", "source_wording": "Strategy", "state": "P", "evidence_ids": ["ev-1"], "unmet_qualifiers": ["professional experience"]},
            {"occurrence_id": "req-u", "source_wording": "German", "state": "U", "evidence_ids": ["ev-1"]},
            {"occurrence_id": "req-e", "source_wording": "Master's degree", "state": "E", "evidence_ids": ["ev-1"], "contradiction": True},
        ]
    }

    for state in coverage["states"]:
        state["evidence_findings"] = [{"evidence_id": "ev-1", **{
            key: state[key] for key in ("state", "unmet_qualifiers", "contradiction") if key in state
        }}]

    annotated = pipeline_stage_runner._annotate_ranking_evidence_from_shortlist_coverage(evidence, coverage)

    assessments = annotated[0]["requirement_assessments"]
    assert {key: value["coverage_state"] for key, value in assessments.items()} == {
        "req-s": "S", "req-p": "P", "req-u": "U", "req-e": "E"
    }
    assert assessments["req-s"]["qualifier_status"] == "supported"
    assert assessments["req-p"]["qualifier_status"] == "partial"
    assert assessments["req-u"]["qualifier_status"] == "unverified"
    assert assessments["req-e"]["qualifier_status"] == "contradicted"
    assert annotated[0]["support_state"] == "unverified"


def test_requirement_aware_shortlist_does_not_use_vector_shortlist_store(monkeypatch) -> None:
    monkeypatch.setattr(
        pipeline_stage_runner,
        "build_evidence_projection",
        lambda profile: {"items": [], "fingerprint": "projection-1"},
    )

    class Store:
        def store_shortlist(self, rows, config):
            raise AssertionError("requirement-aware rows are not vector shortlist rows")

        def store_shortlist_admission_ledger(self, rows, diagnostics, run_id, config):
            return None

    job = {
        "job_url": "https://example.test/job-1",
        "title": "Data Analyst",
        "description": "Analyze data and report findings.",
        "retrieval_strategy": "vector_cosine_v1",
        "requirement_coverage": [
            {"requirement_id": "required_skill:python", "status": "unknown"}
        ],
    }

    admitted, *_ = pipeline_stage_runner._execute_requirement_aware_shortlist_stage(
        run_id="run-1",
        state={},
        profile={"revision": "profile-1"},
        passed_jobs=[job],
        config={
            "pipeline": {
                "retrieval_strategy": "lexical_v1",
                "shortlist_strategy": "core_pareto_evidence_v1",
                "shortlist_policy": "requirement_aware_v1",
            }
        },
        reporter=None,
        pipeline_store=Store(),
    )

    assert admitted


def test_requirement_aware_retrieval_passes_and_honors_run_cancellation(monkeypatch) -> None:
    cancelled = False
    observed_config: dict = {}
    monkeypatch.setattr(
        pipeline_stage_runner,
        "build_evidence_projection",
        lambda profile: {"items": [], "fingerprint": "projection-cancel"},
    )

    def retrieve(*args, **kwargs):
        nonlocal cancelled
        observed_config.update(kwargs["config"])
        assert observed_config["_embedding_cancellation_event"] is cancellation_check
        cancelled = True
        return {"assessment_candidates": []}

    def cancellation_check() -> bool:
        return cancelled

    monkeypatch.setattr(pipeline_stage_runner, "retrieve_evidence_bundle", retrieve)
    with pytest.raises(RuntimeError, match="Cancelled during evidence retrieval"):
        pipeline_stage_runner._execute_requirement_aware_shortlist_stage(
            run_id="run-cancel",
            state={},
            profile={"revision": "profile-cancel"},
            passed_jobs=[{"job_url": "https://example.test/cancel"}],
            config={"pipeline": {"shortlist_strategy": "core_pareto_evidence_v1"}},
            reporter=None,
            pipeline_store=type("Store", (), {"store_shortlist_admission_ledger": lambda *args: None})(),
            cancellation_check=cancellation_check,
            cancellation_error_cls=RuntimeError,
        )


def test_requirement_aware_shortlist_assesses_full_pool_before_compact_selection(monkeypatch) -> None:
    calls: list[int] = []
    monkeypatch.setattr(
        pipeline_stage_runner,
        "build_evidence_projection",
        lambda profile: {"items": [{"evidence_id": "profile-item"}], "fingerprint": "projection-1"},
    )

    assessment_candidates = [
        {
            "evidence_id": f"ev-{index}",
            "requirement_assessments": {
                "req-1": {
                    "qualified_support": index < 3,
                    "canonical_match": index < 3,
                    "no_canonical_match": index >= 3,
                    "qualifier_status": "verified" if index < 3 else "unverified",
                }
            },
        }
        for index in range(4)
    ]

    def retrieve(*args, **kwargs):
        calls.append(int(args[2]))
        return {
            "selected_evidence": assessment_candidates[:1],
            "assessment_candidates": assessment_candidates,
            "unselected_top_candidates": [],
        }

    monkeypatch.setattr(pipeline_stage_runner, "retrieve_evidence_bundle", retrieve)
    job = {
        "job_url": "https://example.test/full-assessment",
        "requirement_occurrences": [
            {"occurrence_id": "req-1", "category": "required", "source_wording": "Python"}
        ],
    }
    state: dict = {}

    admitted, *_ = pipeline_stage_runner._execute_requirement_aware_shortlist_stage(
        run_id="run-full-assessment",
        state=state,
        profile={"revision": "profile-1"},
        passed_jobs=[job],
        config={"pipeline": {"shortlist_strategy": "core_pareto_evidence_v1"}},
        reporter=None,
        pipeline_store=type("Store", (), {
            "store_shortlist": lambda self, rows, config: None,
            "store_shortlist_admission_ledger": lambda self, rows, diagnostics, run_id, config: None,
        })(),
    )

    assert calls == [3]
    assert admitted[0]["coverage"]["states"][0]["state"] == "S"
    assert admitted[0]["coverage"]["states"][0]["evidence_ids"] == ["ev-0", "ev-1", "ev-2"]
    assert len(admitted[0]["stage5_evidence"]) == 3
    assert {row["evidence_id"] for row in admitted[0]["stage5_evidence"]} == {"ev-0", "ev-1", "ev-2"}
    assert state["shortlist_diagnostics"]["assessment_fingerprint"]


def test_requirement_aware_shortlist_shares_semantic_runtime_state_across_jobs(monkeypatch) -> None:
    seen_runtime_states: list[dict] = []
    monkeypatch.setattr(
        pipeline_stage_runner,
        "build_evidence_projection",
        lambda profile: {"items": [{"evidence_id": "profile-item"}], "fingerprint": "projection-1"},
    )

    def retrieve(*_args, runtime_state, **_kwargs):
        seen_runtime_states.append(runtime_state)
        return {"assessment_candidates": [], "selected_evidence": [], "unselected_top_candidates": []}

    monkeypatch.setattr(pipeline_stage_runner, "retrieve_evidence_bundle", retrieve)
    state: dict = {}
    pipeline_stage_runner._execute_requirement_aware_shortlist_stage(
        run_id="run-shared-semantic-context",
        state=state,
        profile={"revision": "profile-1"},
        passed_jobs=[
            {"job_url": "https://example.test/one", "required_skills": ["Python"]},
            {"job_url": "https://example.test/two", "required_skills": ["Python"]},
        ],
        config={"pipeline": {"shortlist_strategy": "core_pareto_evidence_v1"}},
        reporter=None,
        pipeline_store=object(),
        persist=False,
    )

    assert len(seen_runtime_states) == 2
    assert seen_runtime_states[0] is seen_runtime_states[1]
    assert state["_semantic_runtime_state"] is seen_runtime_states[0]


def test_coverage_reuse_fingerprint_tracks_complete_embedding_contract() -> None:
    common = {
        "pipeline": {"shortlist_strategy": "core_pareto_evidence_v1"},
        "evidence_retrieval": {
            "semantic_alignment": {
                "enabled": True,
                "embedding_backend": "google_gemini",
                "model": "gemini-embedding-001",
                "embedding_dimension": 768,
                "document_instruction": "Represent candidate evidence",
            }
        },
    }
    changed = {
        **common,
        "evidence_retrieval": {
            "semantic_alignment": {
                **common["evidence_retrieval"]["semantic_alignment"],
                "document_instruction": "Represent job requirements",
            }
        },
    }
    common_components = pipeline_stage_runner._coverage_fingerprint_components(
        {"required_skills": ["Python"]}, "job-1", {"revision": "p1"}, {"fingerprint": "e1"}, common, []
    )
    changed_components = pipeline_stage_runner._coverage_fingerprint_components(
        {"required_skills": ["Python"]}, "job-1", {"revision": "p1"}, {"fingerprint": "e1"}, changed, []
    )

    assert common_components["retrieval_policy"]["embedding_contract"]["fingerprint"] != (
        changed_components["retrieval_policy"]["embedding_contract"]["fingerprint"]
    )


def test_requirement_aware_shortlist_consumes_verified_responsibility_support(monkeypatch) -> None:
    monkeypatch.setattr(
        pipeline_stage_runner,
        "build_evidence_projection",
        lambda profile: {"items": [{"evidence_id": "ev-responsibility"}], "fingerprint": "projection-1"},
    )
    monkeypatch.setattr(
        pipeline_stage_runner,
        "retrieve_evidence_bundle",
        lambda *args, **kwargs: {
            "assessment_candidates": [{"evidence_id": "ev-responsibility"}],
            "responsibility_support": {"canonical": {"resp-1": ["ev-responsibility"]}, "pool": {}},
        },
    )

    admitted, *_ = pipeline_stage_runner._execute_requirement_aware_shortlist_stage(
        run_id="run-responsibility-support",
        state={},
        profile={"revision": "profile-1"},
        passed_jobs=[
            {
                "job_url": "https://example.test/responsibility-support",
                "requirement_occurrences": [
                    {
                        "occurrence_id": "duties-1",
                        "source_requirement_id": "resp-1",
                        "category": "duties",
                        "source_wording": "Coordinate project stakeholders",
                    }
                ],
            }
        ],
        config={"pipeline": {"shortlist_strategy": "core_pareto_evidence_v1"}},
        reporter=None,
        pipeline_store=type(
            "Store",
            (),
            {
                "store_shortlist": lambda self, rows, config: None,
                "store_shortlist_admission_ledger": lambda self, rows, diagnostics, run_id, config: None,
            },
        )(),
    )

    coverage = admitted[0]["coverage"]
    assert coverage["duties"]["supported"] == 1
    assert coverage["duties"]["ratio"] == 1.0
    assert coverage["states"][0]["state"] == "S"
    assert coverage["states"][0]["evidence_ids"] == ["ev-responsibility"]


def test_requirement_aware_shortlist_display_selection_does_not_change_assessment(monkeypatch) -> None:
    job = {
        "job_url": "https://example.test/display-independent",
        "requirement_occurrences": [
            {"occurrence_id": "req-1", "category": "required", "source_wording": "Python"}
        ],
    }
    candidates = [
        {
            "evidence_id": f"ev-{index}",
            "requirement_assessments": {
                "req-1": {
                    "qualified_support": index == 0,
                    "canonical_match": True,
                    "qualifier_status": "verified" if index == 0 else "unverified",
                }
            },
        }
        for index in range(4)
    ]

    def run(selected_count: int) -> tuple[dict, dict]:
        monkeypatch.setattr(
            pipeline_stage_runner,
            "build_evidence_projection",
            lambda profile: {"items": [], "fingerprint": "projection-1"},
        )
        monkeypatch.setattr(
            pipeline_stage_runner,
            "retrieve_evidence_bundle",
            lambda *args, **kwargs: {
                "selected_evidence": candidates[:selected_count],
                "assessment_candidates": candidates,
                "unselected_top_candidates": [],
            },
        )
        state: dict = {}
        admitted, *_ = pipeline_stage_runner._execute_requirement_aware_shortlist_stage(
            run_id=f"run-{selected_count}",
            state=state,
            profile={"revision": "profile-1"},
            passed_jobs=[job],
            config={"pipeline": {"shortlist_strategy": "core_pareto_evidence_v1"}},
            reporter=None,
            pipeline_store=type("Store", (), {
                "store_shortlist": lambda self, rows, config: None,
                "store_shortlist_admission_ledger": lambda self, rows, diagnostics, run_id, config: None,
            })(),
        )
        return admitted[0], state["shortlist_diagnostics"]

    one, one_diagnostics = run(1)
    three, three_diagnostics = run(3)

    assert one["coverage"] == three["coverage"]
    assert one_diagnostics["assessment_fingerprint"] == three_diagnostics["assessment_fingerprint"]
    assert one_diagnostics["decision_fingerprint"] == three_diagnostics["decision_fingerprint"]


def test_stage5_payload_separates_confirmed_gaps_from_unknowns_and_preserves_clause_coverage() -> None:
    parent = {
        "occurrence_id": "req-or",
        "state": "S",
        "evidence_ids": ["ev-a"],
        "satisfying_child_ids": ["req-a"],
        "provenance": 2,
    }
    row = {
        "coverage": {
            "states": [
                parent,
                {"occurrence_id": "req-e", "state": "E", "evidence_ids": []},
                {"occurrence_id": "req-u", "state": "U", "evidence_ids": []},
            ],
            "compound_diagnostics": [
                {"occurrence_id": "req-b", "state": "E"},
            ],
        }
    }

    evidence, qualifiers, gaps, unknowns, coverage = pipeline_stage_runner._stage5_evidence_payload(
        row, [{"evidence_id": "ev-a", "qualifier_status": "supported"}]
    )

    assert [item["occurrence_id"] for item in gaps] == ["req-e"]
    assert [item["occurrence_id"] for item in unknowns] == ["req-u"]
    assert qualifiers[0]["evidence_id"] == "ev-a"
    assert coverage["states"][0]["satisfying_child_ids"] == ["req-a"]


def test_stage6_to_stage7_handoff_roundtrip_preserves_clause_coverage_and_unknowns() -> None:
    row = {
        "job_url": "https://example.test/job-1",
        "score_status": "valid",
        "final_rank": 1,
        "candidate_profile_revision": "profile-1",
        "stage5_admission": {"admitted": True},
        "stage5_evidence": [{"evidence_id": "ev-a"}],
        "confirmed_gaps": [{"occurrence_id": "req-e", "state": "E"}],
        "confirmed_unknowns": [{"occurrence_id": "req-u", "state": "U"}],
        "clause_coverage": {
            "states": [{
                "occurrence_id": "req-or",
                "state": "S",
                "evidence_ids": ["ev-a"],
                "satisfying_child_ids": ["req-a"],
                "provenance": 2,
            }]
        },
    }

    payload = build_stage_6_to_7_handoff(row)
    roundtrip = deserialize_stage_6_to_7_handoff(payload)

    assert roundtrip is not None
    assert roundtrip["confirmed_unknowns"] == [{"occurrence_id": "req-u", "state": "U"}]
    assert roundtrip["clause_coverage"]["states"][0]["satisfying_child_ids"] == ["req-a"]
    assert roundtrip["clause_coverage"]["states"][0]["provenance"] == 2


def _stage5_store():
    return type(
        "Store",
        (),
        {
            "store_shortlist": lambda self, rows, config: None,
            "store_shortlist_admission_ledger": lambda self, rows, diagnostics, run_id, config: None,
        },
    )()


def test_rejected_stale_coverage_fields_are_shadowed_and_recomputed_preserving_history(monkeypatch) -> None:
    from fitcv.contracts import build_coverage_fingerprints

    monkeypatch.setattr(
        pipeline_stage_runner,
        "build_evidence_projection",
        lambda profile: {"items": [{"evidence_id": "ev-current"}], "fingerprint": "projection-current"},
    )

    def fake_retrieve(profile, job, top_k, *, config=None, evidence_projection=None, runtime_state=None):
        if job["job_url"] == "https://example.test/fresh-winner":
            return {
                "assessment_candidates": [
                    {
                        "evidence_id": "ev-fresh-win",
                        "requirement_assessments": {
                            "req-fresh": {
                                "qualified_support": True,
                                "canonical_match": True,
                                "qualifier_status": "verified",
                            }
                        },
                    }
                ]
            }
        return {
            "assessment_candidates": [
                {
                    "evidence_id": "ev-fresh-loss",
                    "requirement_assessments": {
                        "req-stale": {
                            "qualified_support": False,
                            "canonical_match": False,
                            "qualifier_status": "unsupported",
                        }
                    },
                }
            ]
        }

    monkeypatch.setattr(pipeline_stage_runner, "retrieve_evidence_bundle", fake_retrieve)

    config = {"pipeline": {"shortlist_strategy": "core_pareto_evidence_v1"}}
    profile = {"revision": "profile-current"}

    stale_fp_job = {
        "job_url": "https://example.test/stale-fp",
        "requirement_occurrences": [{"occurrence_id": "req-stale", "category": "required", "source_wording": "Python"}],
        "coverage": {
            "states": [{"occurrence_id": "req-stale", "category": "required", "state": "S", "assessment_complete": True}],
            "required": {"supported": 1, "partial": 0, "not_evidenced": 0, "unknown": 0, "total": 1, "ratio": 1.0, "active": True},
            "duties": {"supported": 0, "partial": 0, "not_evidenced": 0, "unknown": 0, "total": 0, "ratio": None, "active": False},
            "preferred": {"supported": 0, "partial": 0, "not_evidenced": 0, "unknown": 0, "total": 0, "ratio": None, "active": False},
            "active_core_mask": {"required": True, "duties": False},
            "assessment_complete": True,
            "failure_derived": False,
        },
        "coverage_summary": {
            "states": [{"occurrence_id": "req-stale", "category": "required", "state": "S", "assessment_complete": True}],
            "required": {"supported": 1, "partial": 0, "total": 1, "ratio": 1.0, "active": True},
        },
        "requirement_coverage": [
            {"occurrence_id": "req-stale", "requirement_id": "req-stale", "support_status": "supported", "evidence_id": "ev-old"}
        ],
        "coverage_fingerprints": build_coverage_fingerprints(
            requirement_contract="requirement_occurrence_v1",
            assessment_inputs={"job_identity": "https://example.test/stale-fp", "candidate_profile_revision": "profile-OLD"},
            evidence_compatibility=[],
            retrieval_policy={"strategy": "lexical_v1", "top_k": 3},
            support_policy="requirement_aware_v1",
        ),
    }
    incomplete_job = {
        "job_url": "https://example.test/incomplete",
        "requirement_occurrences": [{"occurrence_id": "req-stale", "category": "required", "source_wording": "Python"}],
        "coverage_summary": {
            "required": {"supported": 1, "total": 1, "ratio": 1.0, "active": True},
            "assessment_complete": False,
        },
        "requirement_coverage": [
            {"occurrence_id": "req-stale", "requirement_id": "req-stale", "support_status": "supported", "evidence_id": "ev-old"}
        ],
        "coverage_fingerprints": build_coverage_fingerprints(
            **pipeline_stage_runner._coverage_fingerprint_components(
                {"job_url": "https://example.test/incomplete", "requirement_occurrences": [{"occurrence_id": "req-stale", "category": "required", "source_wording": "Python"}]},
                "https://example.test/incomplete",
                profile,
                {"fingerprint": "projection-current"},
                config,
                [{"occurrence_id": "req-stale", "requirement_id": "req-stale", "support_status": "supported", "evidence_id": "ev-old"}],
            )
        ),
    }
    failure_job = {
        "job_url": "https://example.test/failure-derived",
        "requirement_occurrences": [{"occurrence_id": "req-stale", "category": "required", "source_wording": "Python"}],
        "coverage": {
            "states": [{"occurrence_id": "req-stale", "category": "required", "state": "S", "failure_derived": True}],
            "failure_derived": True,
        },
        "requirement_coverage": [
            {"occurrence_id": "req-stale", "requirement_id": "req-stale", "support_status": "supported", "evidence_id": "ev-old", "failure_derived": True}
        ],
    }
    fresh_winner = {
        "job_url": "https://example.test/fresh-winner",
        "requirement_occurrences": [{"occurrence_id": "req-fresh", "category": "required", "source_wording": "SQL"}],
    }

    original_stale_snapshot = dict(stale_fp_job)
    state: dict = {}
    admitted, *_ = pipeline_stage_runner.execute_shortlist_stage(
        run_id="run-stale-rejection",
        state=state,
        profile=profile,
        passed_jobs=[stale_fp_job, incomplete_job, failure_job, fresh_winner],
        config=config,
        vector_top_n=50,
        reporter=None,
        pipeline_store=_stage5_store(),
        run_vector_search=lambda *args, **kwargs: {},
        materialize_scoring_shortlist=lambda rows, jobs: rows,
        unique_job_urls=lambda rows: [],
        raw_shortlist_anomaly_urls=lambda rows, jobs: [],
        capacity=1,
    )

    assert [row["job_url"] for row in admitted] == ["https://example.test/fresh-winner"]
    # Input historical dict was not mutated in place
    assert stale_fp_job["coverage"] == original_stale_snapshot["coverage"]
    assert stale_fp_job["coverage_summary"] == original_stale_snapshot["coverage_summary"]
    assert stale_fp_job["requirement_coverage"] == original_stale_snapshot["requirement_coverage"]

    rejections = state["shortlist_diagnostics"]["coverage_reuse_rejections"]
    assert set(rejections) == {
        "https://example.test/stale-fp",
        "https://example.test/incomplete",
        "https://example.test/failure-derived",
    }
    history = state["shortlist_diagnostics"]["historical_coverage_by_job"]
    assert history["https://example.test/stale-fp"]["coverage"]["states"][0]["state"] == "S"
    manifest_by_url = {row["job_url"]: row for row in state["shortlist_admission_manifest"]["rows"]}
    for rejected_url in ("https://example.test/stale-fp", "https://example.test/incomplete", "https://example.test/failure-derived"):
        assert manifest_by_url[rejected_url]["support_tier"] == "unresolved"
        assert manifest_by_url[rejected_url]["coverage"]["states"][0]["state"] == "U"
        assert manifest_by_url[rejected_url]["admitted"] is False


def test_valid_current_fingerprints_and_complete_coverage_remain_reusable(monkeypatch) -> None:
    from fitcv.contracts import build_coverage_fingerprints

    monkeypatch.setattr(
        pipeline_stage_runner,
        "build_evidence_projection",
        lambda profile: {"items": [{"evidence_id": "ev-1"}], "fingerprint": "projection-valid"},
    )
    monkeypatch.setattr(
        pipeline_stage_runner,
        "retrieve_evidence_bundle",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("valid coverage must be reused without retrieval")),
    )

    config = {"pipeline": {"shortlist_strategy": "core_pareto_evidence_v1"}}
    profile = {"revision": "profile-valid"}
    evidence_items = [
        {"occurrence_id": "req-1", "requirement_id": "req-1", "support_status": "supported", "evidence_id": "ev-1", "content_hash": "h1"}
    ]
    base_job = {
        "job_url": "https://example.test/valid-reuse",
        "requirement_occurrences": [{"occurrence_id": "req-1", "category": "required", "source_wording": "Python"}],
        "requirement_coverage": evidence_items,
    }
    fingerprints = build_coverage_fingerprints(
        **pipeline_stage_runner._coverage_fingerprint_components(
            base_job,
            "https://example.test/valid-reuse",
            profile,
            {"fingerprint": "projection-valid"},
            config,
            evidence_items,
        )
    )
    reusable_job = {
        **base_job,
        "coverage_fingerprints": fingerprints,
        "coverage": {
            "states": [{"occurrence_id": "req-1", "category": "required", "state": "S", "assessment_complete": True, "failure_derived": False}],
            "required": {"supported": 1, "partial": 0, "not_evidenced": 0, "unknown": 0, "total": 1, "ratio": 1.0, "active": True},
            "duties": {"supported": 0, "partial": 0, "not_evidenced": 0, "unknown": 0, "total": 0, "ratio": None, "active": False},
            "preferred": {"supported": 0, "partial": 0, "not_evidenced": 0, "unknown": 0, "total": 0, "ratio": None, "active": False},
            "active_core_mask": {"required": True, "duties": False},
            "assessment_complete": True,
            "failure_derived": False,
        },
    }

    state: dict = {}
    admitted, *_ = pipeline_stage_runner._execute_requirement_aware_shortlist_stage(
        run_id="run-valid-reuse",
        state=state,
        profile=profile,
        passed_jobs=[reusable_job],
        config=config,
        reporter=None,
        pipeline_store=_stage5_store(),
    )

    assert len(admitted) == 1
    assert state["shortlist_diagnostics"]["coverage_reuse_rejections"] == {}
    assert admitted[0]["coverage"]["required"]["supported"] == 1

    refreshed = []

    def retrieve(_profile, job, *_args, **_kwargs):
        refreshed.append(job["job_family"])
        return {}

    monkeypatch.setattr(pipeline_stage_runner, "retrieve_evidence_bundle", retrieve)
    state = {}
    pipeline_stage_runner._execute_requirement_aware_shortlist_stage(
        run_id="run-role-changed",
        state=state,
        profile=profile,
        passed_jobs=[{**reusable_job, "job_family": "risk_and_compliance"}],
        config=config,
        reporter=None,
        pipeline_store=_stage5_store(),
    )
    assert refreshed == ["risk_and_compliance"]
    assert reusable_job["job_url"] in state["shortlist_diagnostics"]["coverage_reuse_rejections"]


def test_degraded_coverage_is_reassessed_on_later_run(monkeypatch) -> None:
    calls = 0
    monkeypatch.setattr(
        pipeline_stage_runner,
        "build_evidence_projection",
        lambda _profile: {"items": [{"evidence_id": "ev-current"}], "fingerprint": "projection-refresh"},
    )

    def retrieve(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        return {
            "assessment_candidates": [{
                "evidence_id": "ev-current",
                "requirement_assessments": {
                    "req-1": {
                        "qualified_support": True,
                        "canonical_match": True,
                        "qualifier_status": "verified",
                    }
                },
            }],
            "semantic_alignment": {
                "requested_enabled": True,
                "enabled": True,
                "disabled_reason": None,
                "lexical_fallback_channels": [],
                "embedding_backend": {"backend_id": "sentence_transformers", "configured_model": "model-a"},
            },
        }

    monkeypatch.setattr(pipeline_stage_runner, "retrieve_evidence_bundle", retrieve)
    degraded = {
        "requested_enabled": True,
        "enabled": False,
        "disabled_reason": "embedding_backend_unavailable",
        "lexical_fallback_channels": ["role_alignment"],
    }
    job = {
        "job_url": "https://example.test/degraded-refresh",
        "requirement_occurrences": [{"occurrence_id": "req-1", "category": "required", "source_wording": "Python"}],
        "semantic_retrieval_provenance": degraded,
        "coverage_fingerprints": {"legacy": True},
        "coverage": {
            "states": [{"occurrence_id": "req-1", "category": "required", "state": "U", "assessment_complete": True}],
            "required": {"supported": 0, "partial": 0, "not_evidenced": 0, "unknown": 1, "total": 1, "ratio": 0.0, "active": True},
            "duties": {"supported": 0, "partial": 0, "not_evidenced": 0, "unknown": 0, "total": 0, "ratio": None, "active": False},
            "preferred": {"supported": 0, "partial": 0, "not_evidenced": 0, "unknown": 0, "total": 0, "ratio": None, "active": False},
            "active_core_mask": {"required": True, "duties": False},
            "assessment_complete": True,
            "failure_derived": False,
        },
    }
    state: dict = {}

    admitted, *_ = pipeline_stage_runner._execute_requirement_aware_shortlist_stage(
        run_id="run-degraded-refresh",
        state=state,
        profile={"revision": "profile-1"},
        passed_jobs=[job],
        config={"pipeline": {"shortlist_strategy": "core_pareto_evidence_v1"}},
        reporter=None,
        pipeline_store=_stage5_store(),
    )

    assert calls == 1
    assert state["shortlist_diagnostics"]["coverage_reuse_rejections"][job["job_url"]] == (
        "prior_semantic_retrieval_degraded_requires_refresh"
    )
    assert admitted[0]["semantic_retrieval_provenance"]["enabled"] is True


def test_deterministic_lexical_provenance_does_not_force_coverage_refresh() -> None:
    deterministic = {
        "requested_enabled": True,
        "enabled": True,
        "disabled_reason": None,
        "lexical_fallback_channels": ["role_alignment"],
        "refreshable_degradation": False,
    }
    transient = {**deterministic, "refreshable_degradation": True}
    assert pipeline_stage_runner._semantic_provenance_is_degraded(deterministic) is False
    assert pipeline_stage_runner._semantic_provenance_is_degraded(transient) is True


def test_unchanged_deterministic_lexical_coverage_is_reused(monkeypatch) -> None:
    monkeypatch.setattr(
        pipeline_stage_runner,
        "build_evidence_projection",
        lambda _profile: {"items": [], "fingerprint": "projection-deterministic-coverage"},
    )
    monkeypatch.setattr(pipeline_stage_runner, "validate_coverage_fingerprints", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(pipeline_stage_runner, "_coverage_is_complete", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(
        pipeline_stage_runner,
        "retrieve_evidence_bundle",
        lambda *_args, **_kwargs: pytest.fail("unchanged deterministic lexical assessment should be reused"),
    )
    job_url = "https://example.test/deterministic-lexical-reuse"
    job = {
        "job_url": job_url,
        "requirement_occurrences": [{"occurrence_id": "req-1", "category": "required", "source_wording": "Python"}],
        "semantic_retrieval_provenance": {
            "requested_enabled": True,
            "enabled": True,
            "disabled_reason": None,
            "lexical_fallback_channels": ["role_alignment"],
            "refreshable_degradation": False,
        },
        "coverage_fingerprints": {"legacy": True},
        "requirement_coverage": [{
            "occurrence_id": "req-1",
            "requirement_id": "req-1",
            "support_status": "supported",
            "evidence_id": "ev-supported",
            "reviewed": True,
        }],
        "coverage": {
            "states": [{"occurrence_id": "req-1", "category": "required", "state": "S", "assessment_complete": True, "evidence_ids": ["ev-supported"]}],
            "required": {"supported": 1, "partial": 0, "not_evidenced": 0, "unknown": 0, "total": 1, "ratio": 1.0, "active": True},
            "duties": {"supported": 0, "partial": 0, "not_evidenced": 0, "unknown": 0, "total": 0, "ratio": None, "active": False},
            "preferred": {"supported": 0, "partial": 0, "not_evidenced": 0, "unknown": 0, "total": 0, "ratio": None, "active": False},
            "active_core_mask": {"required": True, "duties": False},
            "assessment_complete": True,
            "failure_derived": False,
        },
    }
    state: dict = {}
    pipeline_stage_runner._execute_requirement_aware_shortlist_stage(
        run_id="run-deterministic-lexical-reuse",
        state=state,
        profile={"revision": "profile-1"},
        passed_jobs=[job],
        config={"pipeline": {"shortlist_strategy": "core_pareto_evidence_v1"}},
        reporter=None,
        pipeline_store=_stage5_store(),
    )
    assert job_url not in state["shortlist_diagnostics"]["coverage_reuse_rejections"]


def test_unresolved_requirement_does_not_repeat_unchanged_retrieval(monkeypatch) -> None:
    monkeypatch.setattr(
        pipeline_stage_runner,
        "build_evidence_projection",
        lambda _profile: {"items": [], "fingerprint": "projection-top-k-no-op"},
    )
    calls = 0

    def retrieve(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        return {
            "assessment_candidates": [{
                "evidence_id": "ev-unverified",
                "requirement_assessments": {
                    "req-1": {
                        "qualified_support": False,
                        "canonical_match": False,
                        "qualifier_status": "unverified",
                        "retryable": True,
                    }
                },
            }]
        }

    monkeypatch.setattr(pipeline_stage_runner, "retrieve_evidence_bundle", retrieve)
    pipeline_stage_runner._execute_requirement_aware_shortlist_stage(
        run_id="run-top-k-only",
        state={},
        profile={"revision": "profile-1"},
        passed_jobs=[{
            "job_url": "https://example.test/top-k-only",
            "requirement_occurrences": [{"occurrence_id": "req-1", "category": "required", "source_wording": "Python"}],
        }],
        config={"pipeline": {"shortlist_strategy": "core_pareto_evidence_v1"}},
        reporter=None,
        pipeline_store=_stage5_store(),
        max_attempts=3,
    )
    assert calls == 1


def test_pre_migration_coverage_snapshot_without_retrieval_identity_is_recomputed(monkeypatch) -> None:
    from fitcv.contracts import build_coverage_fingerprints

    retrieval_calls: list[int] = []

    def retrieve(_profile, _job, top_k, *, config=None, evidence_projection=None, runtime_state=None):
        retrieval_calls.append(top_k)
        return {
            "assessment_candidates": [
                {
                    "evidence_id": "ev-current",
                    "content_hash": "current-content",
                    "requirement_assessments": {
                        "req-1": {
                            "qualified_support": True,
                            "canonical_match": True,
                            "qualifier_status": "verified",
                        }
                    },
                }
            ]
        }

    monkeypatch.setattr(
        pipeline_stage_runner,
        "build_evidence_projection",
        lambda profile: {"items": [{"evidence_id": "ev-1"}], "fingerprint": "projection-historical"},
    )
    monkeypatch.setattr(pipeline_stage_runner, "retrieve_evidence_bundle", retrieve)
    profile = {"revision": "profile-historical"}
    historical_config = {
        "pipeline": {"shortlist_strategy": "core_pareto_evidence_v1"},
        "cv_analysis": {"experience_evidence_mode": "full"},
    }
    current_config = {
        "pipeline": {"shortlist_strategy": "core_pareto_evidence_v1"},
        "evidence_retrieval": {"experience_evidence_mode": "full"},
    }
    evidence_items = [
        {
            "occurrence_id": "req-1",
            "requirement_id": "req-1",
            "support_status": "supported",
            "evidence_id": "ev-1",
            "content_hash": "content-1",
        }
    ]
    historical_job = {
        "job_url": "https://example.test/pre-migration-reuse",
        "requirement_occurrences": [
            {"occurrence_id": "req-1", "category": "required", "source_wording": "Python"}
        ],
        "requirement_coverage": evidence_items,
    }
    historical_fingerprints = build_coverage_fingerprints(
        requirement_contract="requirement_occurrence_v1",
        assessment_inputs={
            "job_identity": historical_job["job_url"],
            "requirements": [],
            "responsibilities": [],
            "preferred_skills": [],
            "requirement_occurrences": historical_job["requirement_occurrences"],
            "candidate_profile_revision": "profile-historical",
            "evidence_projection_fingerprint": "projection-historical",
        },
        evidence_compatibility=[
            {
                "occurrence_id": "req-1",
                "evidence_id": "ev-1",
                "evidence_revision": None,
                "revision": None,
                "content_hash": "content-1",
                "evidence_content_hash": None,
                "projection_version": None,
            }
        ],
        retrieval_policy={"strategy": "hybrid_rrf_v1", "top_k": 3},
        support_policy="requirement_aware_v1",
    )
    assert historical_fingerprints["fingerprint"] == (
        "2be146fc4792c5fb7d626f8841cb42e402c9789ca0321bf6315b69ae2604c3ea"
    )
    historical_job["coverage_fingerprints"] = historical_fingerprints
    historical_job["coverage"] = {
        "states": [
            {
                "occurrence_id": "req-1",
                "category": "required",
                "state": "S",
                "assessment_complete": True,
                "failure_derived": False,
            }
        ],
        "required": {"supported": 1, "partial": 0, "not_evidenced": 0, "unknown": 0, "total": 1, "ratio": 1.0, "active": True},
        "duties": {"supported": 0, "partial": 0, "not_evidenced": 0, "unknown": 0, "total": 0, "ratio": None, "active": False},
        "preferred": {"supported": 0, "partial": 0, "not_evidenced": 0, "unknown": 0, "total": 0, "ratio": None, "active": False},
        "active_core_mask": {"required": True, "duties": False},
        "assessment_complete": True,
        "failure_derived": False,
    }

    state: dict = {}
    admitted, *_ = pipeline_stage_runner._execute_requirement_aware_shortlist_stage(
        run_id="run-pre-migration-reuse",
        state=state,
        profile=profile,
        passed_jobs=[historical_job],
        config=current_config,
        reporter=None,
        pipeline_store=_stage5_store(),
    )

    assert len(admitted) == 1
    assert retrieval_calls == [3]
    assert admitted[0]["coverage"]["required"]["supported"] == 1
    assert state["shortlist_diagnostics"]["coverage_reuse_rejections"][historical_job["job_url"]] == (
        "coverage_fingerprint_assessment_inputs_stale"
    )


def test_current_fingerprint_does_not_reuse_coverage_missing_a_current_occurrence(monkeypatch) -> None:
    from fitcv.contracts import build_coverage_fingerprints

    monkeypatch.setattr(
        pipeline_stage_runner,
        "build_evidence_projection",
        lambda profile: {"items": [{"evidence_id": "ev-current"}], "fingerprint": "projection-current"},
    )
    retrieval_calls: list[int] = []

    def retrieve(_profile, _job, top_k, *, config=None, evidence_projection=None, runtime_state=None):
        retrieval_calls.append(top_k)
        return {
            "assessment_candidates": [
                {
                    "evidence_id": "ev-current-python",
                    "requirement_assessments": {
                        "req-python": {
                            "qualified_support": True,
                            "canonical_match": True,
                            "qualifier_status": "supported",
                        },
                        "req-sql": {
                            "qualified_support": True,
                            "canonical_match": True,
                            "qualifier_status": "supported",
                        },
                    },
                }
            ]
        }

    monkeypatch.setattr(pipeline_stage_runner, "retrieve_evidence_bundle", retrieve)
    config = {"pipeline": {"shortlist_strategy": "core_pareto_evidence_v1"}}
    profile = {"revision": "profile-current"}
    job = {
        "job_url": "https://example.test/incomplete-current-coverage",
        "requirement_occurrences": [
            {"occurrence_id": "req-python", "category": "required", "source_wording": "Python"},
            {"occurrence_id": "req-sql", "category": "required", "source_wording": "SQL"},
        ],
        "requirement_coverage": [
            {
                "occurrence_id": "req-python",
                "requirement_id": "req-python",
                "support_status": "supported",
                "evidence_id": "ev-current",
            }
        ],
    }
    job["coverage_fingerprints"] = build_coverage_fingerprints(
        **pipeline_stage_runner._coverage_fingerprint_components(
            job,
            job["job_url"],
            profile,
            {"fingerprint": "projection-current"},
            config,
            job["requirement_coverage"],
        )
    )
    job["coverage"] = {
        "states": [
            {
                "occurrence_id": "req-python",
                "category": "required",
                "state": "S",
                "assessment_complete": True,
            }
        ],
        "required": {"supported": 1, "partial": 0, "not_evidenced": 0, "unknown": 0, "total": 1, "ratio": 1.0, "active": True},
        "duties": {"supported": 0, "partial": 0, "not_evidenced": 0, "unknown": 0, "total": 0, "ratio": None, "active": False},
        "preferred": {"supported": 0, "partial": 0, "not_evidenced": 0, "unknown": 0, "total": 0, "ratio": None, "active": False},
        "active_core_mask": {"required": True, "duties": False},
        "assessment_complete": True,
        "failure_derived": False,
    }
    state: dict = {}

    admitted, *_ = pipeline_stage_runner._execute_requirement_aware_shortlist_stage(
        run_id="run-incomplete-current-coverage",
        state=state,
        profile=profile,
        passed_jobs=[job],
        config=config,
        reporter=None,
        pipeline_store=_stage5_store(),
    )

    assert retrieval_calls == [3]
    assert [state["occurrence_id"] for state in admitted[0]["coverage"]["states"]] == ["req-python", "req-sql"]
    assert state["shortlist_diagnostics"]["coverage_reuse_rejections"][job["job_url"]] == "coverage_incomplete_or_failure_derived"


def test_active_shortlist_runner_bounded_reassessment_resolves_before_capacity(monkeypatch) -> None:

    monkeypatch.setattr(
        pipeline_stage_runner,
        "build_evidence_projection",
        lambda profile: {"items": [{"evidence_id": "ev-1"}], "fingerprint": "projection-1"},
    )

    retrieval_calls: list[str] = []

    def fake_retrieve(profile, job, top_k, *, config=None, evidence_projection=None, runtime_state=None):
        retrieval_calls.append(job["job_url"])
        if job["job_url"] == "https://example.test/retryable":
            raise TimeoutError("transient timeout")
        return {
            "assessment_candidates": [
                {
                    "evidence_id": "ev-rel",
                    "requirement_assessments": {
                        "req-u": {"qualified_support": False, "canonical_match": False, "qualifier_status": "unverified"}
                    },
                }
            ]
        }

    monkeypatch.setattr(pipeline_stage_runner, "retrieve_evidence_bundle", fake_retrieve)

    reassess_calls: list[tuple[str, int]] = []

    def reassess(row: dict, retryable_states: list[dict], attempt: int) -> list[dict]:
        reassess_calls.append((row["canonical_job_identity"], attempt))
        return [
            {
                "occurrence_id": "req-retry",
                "requirement_id": "req-retry",
                "support_status": "supported",
                "qualifier_status": "verified",
                "evidence_id": "ev-reassessed",
                "evidence_revision": "rev-2",
            }
        ]

    state: dict = {}
    admitted, *_ = pipeline_stage_runner.execute_shortlist_stage(
        run_id="run-reassess-resolve",
        state=state,
        profile={"revision": "profile-1"},
        passed_jobs=[
            {
                "job_url": "https://example.test/unresolved",
                "requirement_occurrences": [{"occurrence_id": "req-u", "category": "required", "source_wording": "Go"}],
            },
            {
                "job_url": "https://example.test/retryable",
                "requirement_occurrences": [{"occurrence_id": "req-retry", "category": "required", "source_wording": "Python"}],
            },
        ],
        config={"pipeline": {"shortlist_strategy": "core_pareto_evidence_v1"}},
        vector_top_n=50,
        reporter=None,
        pipeline_store=_stage5_store(),
        run_vector_search=lambda *args, **kwargs: {},
        materialize_scoring_shortlist=lambda rows, jobs: rows,
        unique_job_urls=lambda rows: [],
        raw_shortlist_anomaly_urls=lambda rows, jobs: [],
        reassess_fn=reassess,
        max_attempts=2,
        capacity=1,
    )

    assert retrieval_calls == ["https://example.test/unresolved", "https://example.test/retryable"]
    assert reassess_calls == [("https://example.test/retryable", 2)]
    assert [row["job_url"] for row in admitted] == ["https://example.test/retryable"]
    assert admitted[0]["support_tier"] == "positive_support"
    assert admitted[0]["coverage"]["states"][0]["state"] == "S"
    assert admitted[0]["stage5_evidence"][0]["evidence_id"] == "ev-reassessed"
    assert state["shortlist_diagnostics"]["reassessment_callback_supported"] is True


def test_active_shortlist_runner_exhausted_and_structural_failures_remain_u(monkeypatch) -> None:
    monkeypatch.setattr(
        pipeline_stage_runner,
        "build_evidence_projection",
        lambda profile: {"items": [], "fingerprint": "projection-1"},
    )

    retrieval_calls: list[str] = []

    def fake_retrieve(profile, job, top_k, *, config=None, evidence_projection=None, runtime_state=None):
        retrieval_calls.append(job["job_url"])
        if job["job_url"] == "https://example.test/structural":
            raise ValueError("malformed_requirement")
        raise TimeoutError("transient_timeout")

    monkeypatch.setattr(pipeline_stage_runner, "retrieve_evidence_bundle", fake_retrieve)

    # 1) Exhausted attempts + structural failure with callback present
    reassess_calls: list[tuple[str, int]] = []

    def failing_reassess(row: dict, retryable_states: list[dict], attempt: int) -> list[dict]:
        reassess_calls.append((row["canonical_job_identity"], attempt))
        raise TimeoutError("still_timing_out")

    jobs = [
        {"job_url": "https://example.test/retryable-exhaust", "requirement_occurrences": [{"occurrence_id": "r1", "category": "required", "source_wording": "Python"}]},
        {"job_url": "https://example.test/structural", "requirement_occurrences": [{"occurrence_id": "r2", "category": "required", "source_wording": "SQL"}]},
    ]
    state_with_cb: dict = {}
    pipeline_stage_runner._execute_requirement_aware_shortlist_stage(
        run_id="run-exhausted",
        state=state_with_cb,
        profile={"revision": "profile-1"},
        passed_jobs=jobs,
        config={"pipeline": {"shortlist_strategy": "core_pareto_evidence_v1"}},
        reporter=None,
        pipeline_store=_stage5_store(),
        reassess_fn=failing_reassess,
        max_attempts=2,
    )

    assert reassess_calls == [("https://example.test/retryable-exhaust", 2)]
    by_url = {row["job_url"]: row for row in state_with_cb["shortlist_admission_manifest"]["rows"]}
    exhausted_state = by_url["https://example.test/retryable-exhaust"]["coverage"]["states"][0]
    assert exhausted_state["state"] == "U"
    assert exhausted_state["retry_eligible"] is False
    assert exhausted_state["unknown_classification"] == "attempt_budget_exhausted"
    structural_state = by_url["https://example.test/structural"]["coverage"]["states"][0]
    assert structural_state["state"] == "U"
    assert structural_state["retry_eligible"] is False
    assert structural_state["unknown_classification"] == "non_retryable_failure"
    assert structural_state["retry_reason"] == "ValueError"

    # 2) The production path retries retryable retrieval failures through the existing bounded callback.
    retrieval_calls.clear()
    state_no_cb: dict = {}
    pipeline_stage_runner._execute_requirement_aware_shortlist_stage(
        run_id="run-no-cb",
        state=state_no_cb,
        profile={"revision": "profile-1"},
        passed_jobs=[{"job_url": "https://example.test/no-cb", "requirement_occurrences": [{"occurrence_id": "r1", "category": "required", "source_wording": "Python"}]}],
        config={"pipeline": {"shortlist_strategy": "core_pareto_evidence_v1"}},
        reporter=None,
        pipeline_store=_stage5_store(),
        reassess_fn=None,
    )
    assert retrieval_calls == [
        "https://example.test/no-cb",
        "https://example.test/no-cb",
    ]
    assert state_no_cb["shortlist_diagnostics"]["reassessment_callback_supported"] is True
    no_cb_row = state_no_cb["shortlist_admission_manifest"]["rows"][0]
    assert no_cb_row["support_tier"] == "unresolved"
    assert no_cb_row["coverage"]["states"][0]["state"] == "U"
    assert no_cb_row["coverage"]["states"][0]["retry_reason"] == "attempt_budget_exhausted"
    assert state_no_cb["shortlist_diagnostics"]["assessment_failures_by_job"][
        "https://example.test/no-cb"
    ] == "TimeoutError"
    assert no_cb_row["coverage"]["assessment_complete"] is False


def test_production_shortlist_retries_transient_failure_without_expanding_presentation_top_k(monkeypatch) -> None:
    monkeypatch.setattr(
        pipeline_stage_runner,
        "build_evidence_projection",
        lambda profile: {"items": [{"evidence_id": "ev-profile"}], "fingerprint": "projection-1"},
    )
    retrieval_top_ks: list[int] = []

    def retrieve(_profile, _job, top_k, *, config=None, evidence_projection=None, runtime_state=None):
        retrieval_top_ks.append(top_k)
        if len(retrieval_top_ks) == 1:
            raise TimeoutError("transient retrieval failure")
        return {
            "assessment_candidates": [
                {
                    "evidence_id": "ev-python-verified",
                    "requirement_assessments": {
                        "req-python": {
                            "qualified_support": True,
                            "canonical_match": True,
                            "qualifier_status": "supported",
                        },
                        "req-strategy": {
                            "qualified_support": True,
                            "canonical_match": True,
                            "qualifier_status": "supported",
                        },
                    },
                }
            ]
        }

    monkeypatch.setattr(pipeline_stage_runner, "retrieve_evidence_bundle", retrieve)
    state: dict = {}
    admitted, *_ = pipeline_stage_runner._execute_requirement_aware_shortlist_stage(
        run_id="run-bounded-production-reassessment",
        state=state,
        profile={"revision": "profile-1"},
        passed_jobs=[
            {
                "job_url": "https://example.test/production-reassessment",
                "requirement_occurrences": [
                    {"occurrence_id": "req-python", "category": "required", "source_wording": "Python"},
                    {"occurrence_id": "req-strategy", "category": "duties", "source_wording": "AI strategy"},
                ],
            }
        ],
        config={"pipeline": {"shortlist_strategy": "core_pareto_evidence_v1"}},
        reporter=None,
        pipeline_store=_stage5_store(),
    )

    assert retrieval_top_ks == [3, 3]
    assert admitted[0]["coverage"]["states"][0]["state"] == "S"
    assert admitted[0]["coverage"]["states"][0]["evidence_ids"] == ["ev-python-verified"]
    assert admitted[0]["coverage"]["states"][1]["evidence_ids"] == ["ev-python-verified"]
    assert state["shortlist_diagnostics"]["reassessment_callback_supported"] is True


def test_transient_retry_preserves_verified_responsibility_support(monkeypatch) -> None:
    monkeypatch.setattr(
        pipeline_stage_runner,
        "build_evidence_projection",
        lambda profile: {"items": [{"evidence_id": "ev-responsibility"}], "fingerprint": "projection-1"},
    )
    successful_bundle = {
        "assessment_candidates": [{"evidence_id": "ev-responsibility"}],
        "responsibility_support": {"pool": {"resp-1": ["ev-responsibility"]}},
    }
    job = {
        "job_url": "https://example.test/responsibility-retry",
        "requirement_occurrences": [
            {
                "occurrence_id": "duties-1",
                "source_requirement_id": "resp-1",
                "category": "duties",
                "source_wording": "Coordinate project stakeholders",
            }
        ],
    }

    monkeypatch.setattr(
        pipeline_stage_runner,
        "retrieve_evidence_bundle",
        lambda *_args, **_kwargs: successful_bundle,
    )
    first_pass, *_ = pipeline_stage_runner._execute_requirement_aware_shortlist_stage(
        run_id="run-responsibility-first-pass",
        state={},
        profile={"revision": "profile-1"},
        passed_jobs=[job],
        config={"pipeline": {"shortlist_strategy": "core_pareto_evidence_v1"}},
        reporter=None,
        pipeline_store=_stage5_store(),
    )

    retry_calls = 0

    def retrieve_with_transient_failure(*_args, **_kwargs):
        nonlocal retry_calls
        retry_calls += 1
        if retry_calls == 1:
            raise TimeoutError("transient retrieval failure")
        return successful_bundle

    monkeypatch.setattr(pipeline_stage_runner, "retrieve_evidence_bundle", retrieve_with_transient_failure)
    retried, *_ = pipeline_stage_runner._execute_requirement_aware_shortlist_stage(
        run_id="run-responsibility-retried",
        state={},
        profile={"revision": "profile-1"},
        passed_jobs=[job],
        config={"pipeline": {"shortlist_strategy": "core_pareto_evidence_v1"}},
        reporter=None,
        pipeline_store=_stage5_store(),
    )

    first_coverage = first_pass[0]["coverage"]
    retry_coverage = retried[0]["coverage"]
    assert retry_calls == 2
    assert retry_coverage["duties"] == first_coverage["duties"]
    first_state = first_coverage["states"][0]
    retry_state = retry_coverage["states"][0]
    assert {
        key: first_state[key]
        for key in ("occurrence_id", "state", "evidence_ids", "provenance")
    } == {
        key: retry_state[key]
        for key in ("occurrence_id", "state", "evidence_ids", "provenance")
    }
    assert retry_state["evidence_ids"] == ["ev-responsibility"]


def test_recall_safe_evaluation_pool_protects_student_role_from_uncertain_seniority_only() -> None:
    student_seniority_only = {
        "job_url": "https://example.test/working-student",
        "title": "Working Student – AI in Strategy",
        "experience_level": "Entry level",
        "seniority": "senior",
    }
    student_confirmed_location = {
        "job_url": "https://example.test/working-student-onsite",
        "title": "Working Student – AI in Strategy",
        "experience_level": "Entry level",
        "seniority": "senior",
    }
    senior_role = {
        "job_url": "https://example.test/senior-role",
        "title": "Senior AI Architect",
        "seniority": "senior",
    }
    pool = pipeline_stage_runner.build_recall_safe_evaluation_pool(
        [student_seniority_only, student_confirmed_location, senior_role],
        passed_jobs=[],
        rejected_jobs=[
            {"job_url": student_seniority_only["job_url"], "reasons": ["seniority_mismatch"]},
            {"job_url": student_confirmed_location["job_url"], "reasons": ["seniority_mismatch", "location_type_excluded"]},
            {"job_url": senior_role["job_url"], "reasons": ["seniority_mismatch"]},
        ],
    )

    assert [row["job_url"] for row in pool] == ["https://example.test/working-student"]
    assert pool[0]["evaluation_pool_reason"] == "student_role_seniority_protected"


@pytest.mark.parametrize("configured_cap", [2, 51])
def test_requirement_aware_shortlist_uses_configured_admission_capacity(monkeypatch, configured_cap) -> None:
    monkeypatch.setattr(pipeline_stage_runner, "retrieve_evidence_bundle", lambda *_args, **_kwargs: {})
    state = {}
    admitted, *_ = pipeline_stage_runner._execute_requirement_aware_shortlist_stage(
        run_id="run-configured-cap",
        state=state,
        profile={},
        passed_jobs=[{"job_url": f"https://example.test/{index}"} for index in range(52)],
        config={"pipeline": {"shortlist_strategy": "core_pareto_evidence_v1", "vector_search_top_n": configured_cap}},
        reporter=None, pipeline_store=object(), persist=False,
    )
    assert len(admitted) == configured_cap
    assert state["shortlist_diagnostics"]["admission_capacity"] == configured_cap


def test_shortlist_confidence_uses_original_raw_layout_after_normalization(monkeypatch) -> None:
    from fitcv.normalize import normalize_job

    raw = {"jobUrl": "https://example.test/shortlist", "description": "Requirements:\n- SQL\n- Valid driver's licence"}
    normalized = normalize_job(raw)
    assert "\n" not in normalized["description"]
    normalized["requirement_occurrences"] = [
        {"occurrence_id": "sql", "source_wording": "SQL", "category": "required"}
    ]
    monkeypatch.setattr(pipeline_stage_runner, "retrieve_evidence_bundle", lambda *_args, **_kwargs: {
        "assessment_candidates": [{"evidence_id": "sql-proof", "requirement_assessments": {
            "sql": {"qualified_support": True, "canonical_match": True}
        }}]
    })
    state = {"raw_jobs": [raw]}
    admitted, *_ = pipeline_stage_runner._execute_requirement_aware_shortlist_stage(
        run_id="raw-shortlist-context", state=state, profile={"skills": ["SQL"]},
        passed_jobs=[normalized], config={"pipeline": {"shortlist_strategy": "core_pareto_evidence_v1"}},
        reporter=None, pipeline_store=object(), persist=False,
    )
    assert admitted[0]["shortlist_uncertainty_reasons"] == ["raw_required_bullet_not_represented"]
    assert [clause["source_wording"] for clause in admitted[0]["coverage"]["states"]] == ["SQL"]


@pytest.mark.parametrize("retry_raises", [False, True])
def test_requirement_aware_cancellation_in_reassessment_does_not_publish(monkeypatch, retry_raises) -> None:
    cancelled = False
    calls: list[str] = []
    writes: list[object] = []
    state: dict = {}
    monkeypatch.setattr(
        pipeline_stage_runner,
        "build_evidence_projection",
        lambda profile: {"items": [], "fingerprint": "projection-cancel-retry"},
    )

    def retrieve(_profile, job, *_args, **_kwargs):
        nonlocal cancelled
        calls.append(job["job_url"])
        if len(calls) <= 2:
            raise TimeoutError("retryable initial retrieval")
        cancelled = True
        if retry_raises:
            raise TimeoutError("retrieval errored as cancellation arrived")
        return {"assessment_candidates": []}

    monkeypatch.setattr(pipeline_stage_runner, "retrieve_evidence_bundle", retrieve)
    with pytest.raises(RuntimeError, match="Cancelled during evidence retrieval"):
        pipeline_stage_runner._execute_requirement_aware_shortlist_stage(
            run_id="run-cancel-retry",
            state=state,
            profile={"revision": "profile"},
            passed_jobs=[
                {"job_url": f"https://example.test/{n}", "required_skills": ["Python"]}
                for n in (1, 2)
            ],
            config={"pipeline": {"shortlist_strategy": "core_pareto_evidence_v1"}},
            reporter=None,
            pipeline_store=type("Store", (), {"store_shortlist_admission_ledger": lambda *args: writes.append(args)})(),
            cancellation_check=lambda: cancelled,
        )

    assert calls == ["https://example.test/1", "https://example.test/2", "https://example.test/1"]
    assert writes == []
    assert "shortlist" not in state


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Used SQL for 3 years", "S"),
        ("Used SQL for 3 months", "P"),
        ("Used SQL for reporting. Managed projects for 3 years.", "P"),
    ],
)
def test_stage_shortlist_assesses_group_duration_against_attributable_fragments(monkeypatch, text, expected) -> None:
    def clause(occurrence_id, **attrs):
        return {
            "clause_id": occurrence_id, "occurrence_id": occurrence_id, "value": occurrence_id,
            "clause_type": "required_skill", "required": True, "source_grounding": "verified",
            "source_spans": [{"source_field": "description", "text": occurrence_id}], **attrs,
        }

    job = {
        "job_url": "https://example.test/qualified-group",
        "mandatory_clauses": [
            clause("SQL or Python", compound_operator="OR", child_occurrence_ids=["SQL", "Python"],
                   qualifiers={"duration": {"months": 24, "comparator": "gte"}}),
            clause("SQL", compound_child=True), clause("Python", compound_child=True),
        ],
    }
    evidence = {
        "evidence_id": "sql-evidence", "text": text, "skills": ["SQL"], "source_section": "experience",
        "requirement_assessments": {"SQL": {
            "canonical_match": True, "qualified_support": True, "qualifier_status": "verified",
        }},
    }
    monkeypatch.setattr(pipeline_stage_runner, "retrieve_evidence_bundle",
                        lambda *args, **kwargs: {"assessment_candidates": [evidence]})
    admitted, *_ = pipeline_stage_runner._execute_requirement_aware_shortlist_stage(
        run_id="run-group",
        state={},
        profile={"revision": "profile"},
        passed_jobs=[job],
        config={"pipeline": {"shortlist_strategy": "core_pareto_evidence_v1"}},
        reporter=None,
        pipeline_store=object(),
    )
    parent = admitted[0]["coverage"]["states"][0]
    assert parent["occurrence_id"] == "SQL or Python"
    assert parent["state"] == expected


def test_stage_shortlist_combines_parts_from_distinct_attributable_records(monkeypatch) -> None:
    def clause(occurrence_id, **attrs):
        return {
            "clause_id": occurrence_id, "occurrence_id": occurrence_id, "value": occurrence_id,
            "clause_type": "required_skill", "required": True, "source_grounding": "verified",
            "source_spans": [{"source_field": "description", "text": occurrence_id}], **attrs,
        }

    job = {
        "job_url": "https://example.test/parts-group",
        "mandatory_clauses": [
            clause("SQL or Python", compound_operator="OR", child_occurrence_ids=["SQL", "Python"],
                   qualifiers={"duration": {"months": 24, "comparator": "gte"},
                               "required_parts": ["ingestion", "testing"]}),
            clause("SQL", compound_child=True), clause("Python", compound_child=True),
        ],
    }
    evidence = [
        {
            "evidence_id": part, "text": f"Used SQL for 3 years on {part}.", "skills": ["SQL"],
            "source_section": "experience", "requirement_assessments": {"SQL": {
                "canonical_match": True, "qualified_support": True, "qualifier_status": "verified",
                "supports_parts": [part],
            }},
        }
        for part in ("ingestion", "testing")
    ]
    monkeypatch.setattr(pipeline_stage_runner, "retrieve_evidence_bundle",
                        lambda *args, **kwargs: {"assessment_candidates": evidence})
    admitted, *_ = pipeline_stage_runner._execute_requirement_aware_shortlist_stage(
        run_id="run-group-parts", state={}, profile={"revision": "profile"},
        passed_jobs=[job], config={"pipeline": {"shortlist_strategy": "core_pareto_evidence_v1"}},
        reporter=None, pipeline_store=object(),
    )
    parent = admitted[0]["coverage"]["states"][0]
    assert parent["state"] == "S"
    assert parent["evidence_ids"] == ["ingestion", "testing"]


@pytest.mark.parametrize(
    ("operator", "qualified_support", "sql_support", "expected"),
    [
        ("AND", True, "supported", "S"), ("OR", True, "supported", "P"),
        ("AND", False, "partial", "S"), ("OR", False, "partial", "P"),
        ("AND", False, "transferable", "P"), ("AND", False, "unverified", "P"),
        ("AND", False, "mixed_transferable", "P"),
    ],
)
def test_stage_shortlist_combines_parts_across_qualified_and_leaves_only(
    monkeypatch, operator, qualified_support, sql_support, expected,
) -> None:
    def clause(occurrence_id, **attrs):
        return {
            "clause_id": occurrence_id, "occurrence_id": occurrence_id, "value": occurrence_id,
            "clause_type": "required_skill", "required": True, "source_grounding": "verified",
            "source_spans": [{"source_field": "description", "text": occurrence_id}], **attrs,
        }

    job = {
        "job_url": "https://example.test/parts-multiple-leaves",
        "mandatory_clauses": [
            clause("group", compound_operator=operator, child_occurrence_ids=["SQL", "Python"],
                   qualifiers={"duration": {"months": 24, "comparator": "gte"},
                               "required_parts": ["ingestion", "testing"]}),
            clause("SQL", compound_child=True), clause("Python", compound_child=True),
        ],
    }

    def retrieve(*args, **kwargs):
        return {"assessment_candidates": [
            {
                "evidence_id": part, "text": f"Used {skill} for 3 years on {part}.", "skills": [skill],
                "source_section": "experience", "requirement_assessments": {skill: {
                    "canonical_match": True, "qualified_support": qualified_support, "qualifier_status": "verified",
                    "support_status": sql_support if skill == "SQL" and sql_support != "mixed_transferable" else "partial",
                    "selected_support": "transferable" if skill == "SQL" and sql_support == "mixed_transferable" else "",
                    "supports_parts": [part],
                }},
            }
            for skill, part in (("SQL", "ingestion"), ("Python", "testing"))
        ]}

    monkeypatch.setattr(pipeline_stage_runner, "retrieve_evidence_bundle", retrieve)
    admitted, *_ = pipeline_stage_runner._execute_requirement_aware_shortlist_stage(
        run_id="run-parts-branches", state={}, profile={"revision": "profile"},
        passed_jobs=[job], config={"pipeline": {"shortlist_strategy": "core_pareto_evidence_v1"}},
        reporter=None, pipeline_store=object(),
    )
    coverage = admitted[0]["coverage"]
    assert coverage["states"][0]["state"] == expected
    assert {row["state"] for row in coverage["compound_diagnostics"]} == {"S" if qualified_support else "P"}

def test_shortlist_prepares_assessment_policy_once_per_batch(monkeypatch):
    resolver = pipeline_stage_runner.build_embedding_contract_fingerprint
    policy_calls = []

    def counted(config):
        policy_calls.append(1)
        return resolver(config)

    monkeypatch.setattr(pipeline_stage_runner, "build_embedding_contract_fingerprint", counted)
    monkeypatch.setattr(pipeline_stage_runner, "retrieve_evidence_bundle", lambda *_a, **_kw: {})
    state = {}
    pipeline_stage_runner._execute_requirement_aware_shortlist_stage(
        run_id="batch-snapshot",
        state=state,
        profile={},
        passed_jobs=[{"job_url": f"https://example.test/{i}", "required_skills": ["Python"]} for i in range(3)],
        config={"pipeline": {"shortlist_strategy": "core_pareto_evidence_v1"}},
        reporter=None,
        pipeline_store=_stage5_store(),
    )
    assert state["shortlist_diagnostics"]["evaluation_pool_size"] == 3
    assert policy_calls == [1]


def test_shortlist_fingerprint_tracks_semantic_policy_changes():
    get = pipeline_stage_runner._coverage_fingerprint_components
    before = get({}, "job", {}, {}, {"skill_synonyms": {"pg": "postgresql"}}, [])
    after = get({}, "job", {}, {}, {"skill_synonyms": {"pg": "power grid"}}, [])
    assert before["retrieval_policy"]["semantic_policy_fingerprint"] != (
        after["retrieval_policy"]["semantic_policy_fingerprint"]
    )


@pytest.mark.parametrize("placeholder", [None, "stale-copied-fingerprint"])
def test_shortlist_refreshes_coverage_when_explicit_semantic_maps_change(monkeypatch, placeholder):
    from fitcv.contracts import build_coverage_fingerprints
    from fitcv.rule_filter import canonicalize_skill
    from fitcv.semantic_snapshot import compile_semantic_policy

    profile, projection = {"revision": "current"}, {"fingerprint": "stable"}
    monkeypatch.setattr(pipeline_stage_runner, "build_evidence_projection", lambda _profile: projection)
    config = {"pipeline": {"shortlist_strategy": "core_pareto_evidence_v1"}}

    def settings(canonical):
        policy = compile_semantic_policy({"skill_synonyms": {"pg": canonical}})
        if placeholder is None:
            policy.pop("policy_fingerprint")
        else:
            policy["policy_fingerprint"] = placeholder
        return {**config, "semantic_policy": policy}

    before, after = settings("postgresql"), settings("power grid")
    assert canonicalize_skill("pg", before) != canonicalize_skill("pg", after)
    job = {
        "job_url": "https://example.test/changed-semantic-policy",
        "requirement_occurrences": [{"occurrence_id": "req-1", "category": "required", "source_wording": "pg"}],
    }
    evidence = [
        {"occurrence_id": "req-1", "requirement_id": "req-1", "support_status": "supported", "evidence_id": "ev-1"}
    ]
    job["requirement_coverage"] = evidence
    job["coverage_fingerprints"] = build_coverage_fingerprints(
        **pipeline_stage_runner._coverage_fingerprint_components(job, job["job_url"], profile, projection, before, evidence),
    )
    job["coverage"] = {
        "states": [{"occurrence_id": "req-1", "category": "required", "state": "S", "assessment_complete": True}],
        "assessment_complete": True,
    }
    retrieved = []

    def retrieve(_profile, _job, _top_k, *, config, **kwargs):
        retrieved.append(canonicalize_skill("pg", config))
        return {}

    monkeypatch.setattr(pipeline_stage_runner, "retrieve_evidence_bundle", retrieve)

    def run(settings):
        state = {}
        pipeline_stage_runner._execute_requirement_aware_shortlist_stage(
            run_id="policy-reuse", state=state, profile=profile, passed_jobs=[job],
            config=settings, reporter=None, pipeline_store=_stage5_store(),
        )
        return state["shortlist_diagnostics"]["coverage_reuse_rejections"]

    assert run(before) == {}
    assert retrieved == []
    assert run(after) == {job["job_url"]: "coverage_fingerprint_retrieval_policy_stale"}
    assert retrieved == ["power grid"]


def test_shortlist_semantic_policy_identity_ignores_fingerprint_metadata():
    from fitcv.semantic_snapshot import compile_semantic_policy

    raw = {"skill_synonyms": {"pg": "postgresql"}}
    compiled = compile_semantic_policy(raw)
    explicit = {**compiled, "policy_fingerprint": "irrelevant"}
    get = pipeline_stage_runner._shortlist_assessment_policy
    def fingerprint(config):
        return get(config)[0]["semantic_policy_fingerprint"]

    assert fingerprint(raw) == compiled["policy_fingerprint"]
    assert fingerprint({"semantic_policy": explicit}) == compiled["policy_fingerprint"]
    explicit["maps"] = {**explicit["maps"], "skill": {"pg": "PostgreSQL"}}
    assert fingerprint({"semantic_policy": explicit}) != compiled["policy_fingerprint"]



def test_real_shortlist_assesses_plain_duty_and_optional_skill_separately():
    from fitcv.contracts import build_requirement_occurrences
    profile = {
        "schema_version": "candidate-profile.v2",
        "skills": ["SQL"],
        "_projected_evidence_pool": [{
            "schema_version": "candidate-evidence.v1", "evidence_id": "dashboard-proof",
            "kind": "project", "source_section": "projects", "parent_id": "project-1",
            "text": "Developed dashboards to monitor campaign performance using SQL.",
            "scoring_context": "Developed dashboards to monitor campaign performance using SQL.",
            "skills": ["SQL"], "title": "Dashboard project", "name": "Dashboard project",
        }],
    }
    job = {"job_url": "job:analytics", "title": "Analytics internship", "responsibilities": ["Develop dashboards"], "preferred_skills": ["SQL", "Kubernetes"]}
    state = {}
    result, *_ = pipeline_stage_runner._execute_requirement_aware_shortlist_stage(
        run_id="plain-duty-support", state=state, profile=profile, passed_jobs=[job],
        config={"pipeline": {"shortlist_strategy": "core_pareto_evidence_v1"}, "evidence_retrieval": {"semantic_alignment": {"enabled": False}}},
        reporter=None, pipeline_store=object(), persist=False,
    )
    by_word = {row["source_wording"]: row for row in result[0]["coverage"]["states"]}
    assert by_word["Develop dashboards"]["state"] == "S"
    assert by_word["Develop dashboards"]["evidence_ids"] == ["dashboard-proof"]
    assert by_word["SQL"]["state"] == "S" and by_word["SQL"]["category"] == "preferred"
    assert by_word["Kubernetes"]["state"] == "U"  # unknown is not a negative review
    assert set(row["occurrence_id"] for row in by_word.values()) == {occ.occurrence_id for occ in build_requirement_occurrences(job)}
    assert result[0]["coverage"]["required"]["total"] == 0



def test_shortlist_duty_proof_does_not_promote_transferable_work():
    items = [
        {"evidence_id": "wrong-tool", "text": "Built dashboards in Power BI.", "name": "Grafana dashboards"},
        {"evidence_id": "cross-fragment", "text": "Built dashboards in Power BI. Reviewed Grafana permissions."},
        {"evidence_id": "future", "text": "Planned to conduct market and competitor research."},
        {"evidence_id": "direct", "text": "Conducted market and competitor research."},
        {"evidence_id": "context", "text": "Supported SOP development and interdepartmental coordination."},
    ]
    profile = {"schema_version": "candidate-profile.v2", "_projected_evidence_pool": [
        {"schema_version": "candidate-evidence.v1", "kind": "project", "source_section": "projects",
         "scoring_context": item["text"], **item} for item in items
    ]}
    job = {"job_url": "job:proof", "title": "Analytics internship", "responsibilities": [
        "Build dashboards in Grafana", "Conduct market and competitor research", "Support stakeholder management.",
    ]}
    result, *_ = pipeline_stage_runner._execute_requirement_aware_shortlist_stage(
        run_id="scoped-duty", state={}, profile=profile, passed_jobs=[job],
        config={"pipeline": {"shortlist_strategy": "core_pareto_evidence_v1"},
                "evidence_retrieval": {"semantic_alignment": {"enabled": False}}},
        reporter=None, pipeline_store=object(), persist=False,
    )
    by_word = {row["source_wording"]: row for row in result[0]["coverage"]["states"]}
    assert by_word["Build dashboards in Grafana"]["state"] == "U"
    assert by_word["Support stakeholder management."]["state"] == "U"
    assert by_word["Conduct market and competitor research"]["state"] == "S"
    assert by_word["Conduct market and competitor research"]["evidence_ids"] == ["direct"]


def test_shortlist_defers_semantic_relevance_without_treating_missing_credential_as_failure(monkeypatch):
    from fitcv import evidence as evidence_module
    from unittest.mock import Mock
    # No credential access or actual Gemini client/request in this test.
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr("fitcv_cp.local_credentials.get_credential", lambda _account: "")
    monkeypatch.setattr("fitcv.embeddings._count_gemini_input_tokens", lambda text, *_args, **_kwargs: len(text.split()))
    monkeypatch.setattr("fitcv.embeddings._get_gemini_client", Mock(side_effect=AssertionError("no provider calls")))
    provider = Mock(return_value={"embedding": None, "failure_scope": "backend", "failure_reason": "credential_error", "failure_detail_code": "embedding_credential_missing", "backend_id": "google_gemini"})
    monkeypatch.setattr(evidence_module, "generate_embedding_with_metadata", provider)
    profile = {"schema_version":"candidate-profile.v2", "skills":["Python", "SQL"], "search_preferences":{"role_families":["analytics"], "target_role":"data analyst"},
               "_projected_evidence_pool":[{"evidence_id":"proof", "kind":"project", "skills":["Python", "SQL"], "text":"Built Python and SQL reports", "scoring_context":"Built Python and SQL reports"}]}
    jobs = [{"job_url":"a-unrelated", "title":"Hairdresser", "responsibilities":["Style hair"]},
            {"job_url":"z-analytics", "title":"Automation & Data Analytics intern", "job_family":"analytics", "responsibilities":["Use Python and SQL in an analytical workflow"], "enrich_reuse_status":"enrichment_fallback"}]
    state = {}
    admitted, *_ = pipeline_stage_runner._execute_requirement_aware_shortlist_stage(
        run_id="mock-missing-credential", state=state, profile=profile, passed_jobs=jobs,
        config={"pipeline":{"vector_search_top_n":1,"shortlist_strategy":"core_pareto_evidence_v1"}, "embedding_backend":"google_gemini", "evidence_retrieval":{"semantic_alignment":{"enabled":True,"model":"gemini-embedding-001","embedding_dimension":768}}},
        reporter=None, pipeline_store=object(), persist=False,
    )
    assert [row["job_url"] for row in admitted] == ["z-analytics"]
    assert provider.call_count == 0
    diag = state["shortlist_diagnostics"]["degraded_selection"]
    assert diag["fallback_used"] and diag["semantic_fallback_jobs"] == 0
    assert diag["reasons"] == ["majority_core_coverage_unresolved"]
    ledger = state["shortlist_admission_manifest"]["rows"]
    assert ledger[0]["admission_reason"] == "within_degraded_relevance_cutoff"
    assert ledger[0]["coverage"]["shortlist_fallback_signals"]["role_fit"] == 1.0
    provenance = [row["coverage"]["coverage_fingerprints"]["components"]["retrieval_policy"]["observed_semantic_provenance"] for row in ledger]
    assert all(p["requested_enabled"] and not p["enabled"] and p["execution_mode"] == "shortlist_proof"
               and p["disabled_reason"] == "semantic_relevance_deferred_to_cv"
               and not p["lexical_fallback_channels"] and not p["refreshable_degradation"]
               and "embedding_failure_reason" not in p for p in provenance)
