"""
@meta
type: test
scope: unit
domain: control_plane_startup
covers:
  - shared dotenv default loading for control-plane entrypoints
tags:
  - fast
  - ci-safe
"""

from __future__ import annotations

from pathlib import Path

import pytest


def test_load_dotenv_defaults_sets_missing_process_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("FITCV_LLM_API_KEY", raising=False)
    (tmp_path / ".env").write_text("FITCV_LLM_API_KEY=test-dotenv-key\n", encoding="utf-8")

    from fitcv_cp.env_defaults import load_dotenv_defaults

    load_dotenv_defaults(tmp_path / ".env")

    assert __import__("os").environ.get("FITCV_LLM_API_KEY") == "test-dotenv-key"


def test_explicit_dotenv_environment_path_supports_worktrees_without_parent_search(monkeypatch, tmp_path):
    import os
    from fitcv_cp.env_defaults import load_dotenv_defaults

    source = tmp_path / "explicit.env"
    source.write_text("GEMINI_API_KEY=dummy-fixture-key\nFITCV_DOTENV_TEST=from-file\n", encoding="utf-8")
    checkout = tmp_path / "worktree"
    checkout.mkdir()
    monkeypatch.chdir(checkout)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("FITCV_DOTENV_TEST", "existing")
    monkeypatch.delenv("FITCV_DOTENV_PATH", raising=False)
    load_dotenv_defaults()
    assert "GEMINI_API_KEY" not in os.environ
    monkeypatch.setenv("FITCV_DOTENV_PATH", str(source))
    load_dotenv_defaults()
    assert os.environ["GEMINI_API_KEY"] == "dummy-fixture-key"
    assert os.environ["FITCV_DOTENV_TEST"] == "existing"
    assert not (checkout / ".env").exists()
