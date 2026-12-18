import threading
from unittest.mock import Mock

import pytest

from fitcv import shortlist_progress
from fitcv.pipeline_stage_runner import run_tracked_vector_shortlist


def test_progress_does_not_claim_success_or_emit_after_cancel(monkeypatch):
    monkeypatch.setattr(shortlist_progress, "HEARTBEAT_SECONDS", 0.01)
    reporter = Mock()
    first_heartbeat = threading.Event()
    reporter.emit.side_effect = lambda operation, *_: (
        first_heartbeat.set() if operation == "shortlist_progress" else None
    )

    with pytest.raises(RuntimeError, match="cancelled"):
        with shortlist_progress.ShortlistProgress(reporter, 1, "google_gemini") as progress:
            with progress.embedding_request():
                assert first_heartbeat.wait(timeout=2)
                raise RuntimeError("cancelled")

    assert progress._thread is not None and not progress._thread.is_alive()
    assert all(call.args[3]["phase"] != "final_snapshot" for call in reporter.emit.call_args_list)


def test_progress_sink_failure_does_not_break_shortlist():
    reporter = Mock()
    reporter.emit.side_effect = OSError("details not for console")
    assert run_tracked_vector_shortlist(
        {}, [], {}, strategy="lexical_v1", top_n=5, reporter=reporter,
        embed_jobs=Mock(side_effect=AssertionError("lexical strategy must not embed")),
        run_vector_search=Mock(return_value={"diagnostics": {}}),
    ) == {"diagnostics": {}}


@pytest.mark.parametrize("effective_strategy", ["lexical_v1", "vector_cosine_v1"])
def test_tracked_vector_shortlist_emits_lexical_fallback_only_when_used(effective_strategy):
    reporter = Mock()
    embed = Mock()

    def search(_profile, _urls, used_config, **_kwargs):
        assert used_config["_shortlist_progress"].total_jobs == 1
        return {"diagnostics": {"fallback_used": True, "effective_strategy": effective_strategy}}

    run_tracked_vector_shortlist(
        {}, [{"job_url": "https://example.test/job"}],
        {"evidence_retrieval": {"semantic_alignment": {"embedding_backend": "google_gemini"}}},
        strategy="vector_cosine_v1", top_n=1, reporter=reporter, embed_jobs=embed,
        run_vector_search=search,
    )
    embed.assert_called_once()
    operations = [call.args[0] for call in reporter.emit.call_args_list]
    assert operations[0] == "shortlist_started"
    assert operations[-1] == "shortlist_progress"
    assert ("shortlist_lexical_fallback" in operations) is (effective_strategy == "lexical_v1")
    assert reporter.emit.call_args.args[3]["processed_jobs"] == 1
