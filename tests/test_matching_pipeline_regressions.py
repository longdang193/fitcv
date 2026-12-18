"""Small, synthetic regressions for matching quality and bounded work."""

import random

from fitcv import evidence
from fitcv.enrich import build_raw_job_fingerprint
from fitcv.shortlist_selection import build_pareto_fronts, dominates


def test_enrichment_reuse_tracks_raw_prompt_text_sector_and_late_source_skill():
    job = {
        "job_url": "https://example.test/jobs/one",
        "description": "Python required.",
        "description_cleaned": "Programming role.",
        "sector": "Education",
        "enrichmentMetadata": {"sourceSkills": [f"skill-{i}" for i in range(16)] + ["Python"]},
    }
    baseline = build_raw_job_fingerprint(job)["fingerprint"]
    for change in (
        {"description": "Python preferred."},
        {"sector": "Healthcare"},
        {"enrichmentMetadata": {"sourceSkills": job["enrichmentMetadata"]["sourceSkills"][:-1] + ["SQL"]}},
    ):
        assert build_raw_job_fingerprint({**job, **change})["fingerprint"] != baseline


def test_ranking_budget_selects_fitting_evidence_when_best_item_is_too_large():
    pool = [
        {"evidence_id": "long", "skills": ["Python", "SQL"], "text": "Built Python and SQL systems. " * 80},
        {"evidence_id": "short", "skills": ["SQL"], "text": "Built a SQL reporting pipeline."},
    ]
    job = {"required_skills": ["Python", "SQL"]}

    assert evidence.select_ranking_evidence(pool, job)[0]["evidence_id"] == "long"
    assert [row["evidence_id"] for row in evidence.select_ranking_evidence(
        pool, job, max_characters=400
    )] == ["short"]
    assert evidence.select_ranking_evidence(pool, job, max_characters=20) == []


def test_retrieval_builds_rationales_only_for_top_channel_candidates(monkeypatch):
    calls = []
    monkeypatch.setattr(
        evidence, "_channel_score_components",
        lambda item, *_args, **_kwargs: {"combined": item["fixture_score"]},
    )

    def rationale(_channel, item, _job):
        calls.append(item["evidence_id"])
        return [item["evidence_id"]]

    monkeypatch.setattr(evidence, "_channel_rationale", rationale)
    pool = [{"evidence_id": str(i), "fixture_score": i / 10} for i in range(10)]
    selected = evidence._select_channel_candidates(
        items=pool, channel=evidence.REQUIRED_SKILL_SUPPORT_CHANNEL,
        job_context={}, pool_size=2, config=None, semantic_settings={}, runtime_state={},
    )
    assert [row["evidence_id"] for row in selected] == calls == ["9", "8"]
    assert [row["channel_rationale"] for row in selected] == [["9"], ["8"]]


def test_shortlist_never_compares_required_only_with_duties_only_legacy_rows():
    required_only = {"coverage_summary": {"required": {"ratio": 1.0}}}
    duties_only = {"coverage_summary": {"duties": {"ratio": 0.1}}}

    assert not dominates(required_only, duties_only)
    assert build_pareto_fronts([required_only, duties_only]) == [[required_only, duties_only]]


def test_shortlist_fronts_match_reference_peeling_for_mixed_masks_and_partial_support():
    rng = random.Random(211)
    rows = []
    for i in range(150):
        mask = {name: rng.choice((True, False)) for name in ("required", "duties")}
        coverage = {"active_core_mask": mask}
        for name, active in mask.items():
            supported = rng.randrange(6) if active else 0
            coverage[name] = {
                "ratio": supported / 5 if active else None,
                "total": 5 if active else 0,
                "supported": supported,
                "partial": rng.randrange(6 - supported) if active else 0,
            }
        rows.append({"job_url": str(i), "coverage": coverage})
    rng.shuffle(rows)
    remaining = list(rows)
    expected = []
    while remaining:
        front = [
            row for row in remaining
            if not any(dominates(other, row) for other in remaining if other is not row)
        ]
        expected.append(sorted(front, key=lambda row: row["job_url"]))
        remaining = [row for row in remaining if row not in front]

    assert build_pareto_fronts(rows) == expected
