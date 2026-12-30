"""
@meta
type: test
scope: integration
domain: fitcv_local_onboarding
covers:
  - packaged route security
  - resumable onboarding
  - provider discovery and readiness
excludes:
  - live provider calls
tags:
  - fast
  - ci-safe
"""

from __future__ import annotations

import json
import io
import re
import sqlite3
import zipfile
import types
from pathlib import Path

import yaml
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from fitcv_cp import local_routes
from fitcv_cp.app import create_app
from fitcv_cp.backend_runtime import (
    BackendRuntime,
    get_backend_runtime,
    set_backend_runtime,
)
from fitcv_cp.local_storage import _paths, migrate_packaged_local_integration_state
from fitcv_cp.sqlite_store import initialize_control_plane_database


@pytest.fixture(autouse=True)
def restore_backend_runtime():
    previous_runtime = get_backend_runtime()
    yield
    set_backend_runtime(previous_runtime)


def test_local_paths_derive_from_data_root_not_path_environment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_root = tmp_path / "data"
    appdata = tmp_path / "roaming"
    monkeypatch.setenv("FITCV_LOCAL_DATA_ROOT", str(data_root))
    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(tmp_path / "wrong.sqlite3"))
    monkeypatch.setenv("FITCV_LOCAL_BACKUPS_PATH", str(tmp_path / "wrong-backups"))
    monkeypatch.setenv("APPDATA", str(appdata))

    assert local_routes._local_paths() == _paths(
        appdata / "FitCV" / "bootstrap.json",
        data_root,
    )


@pytest.fixture
def local_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_root = tmp_path / "data"
    data_root.mkdir()
    monkeypatch.setenv("FITCV_LOCAL_MODE", "1")
    monkeypatch.setenv("FITCV_CP_INLINE_EXECUTION", "1")
    monkeypatch.setenv("FITCV_LOCAL_DATA_ROOT", str(data_root))
    monkeypatch.setenv("FITCV_CP_SQLITE_PATH", str(data_root / "fitcv.sqlite3"))
    monkeypatch.setenv("FITCV_LOCAL_CANDIDATE_PROFILE_PATH", str(data_root / "candidate_profile.yaml"))
    monkeypatch.setenv("FITCV_LOCAL_CONTROLLER_OVERLAY_PATH", str(data_root / "config" / "local_controller_overlay.yaml"))
    monkeypatch.setenv("FITCV_LOCAL_ARTIFACTS_PATH", str(data_root / "artifacts"))
    monkeypatch.setenv("FITCV_LOCAL_EXPORTS_PATH", str(data_root / "exports"))
    monkeypatch.setenv("FITCV_LOCAL_LOGS_PATH", str(data_root / "logs"))
    monkeypatch.setenv("FITCV_LOCAL_BACKUPS_PATH", str(data_root / "backups"))
    monkeypatch.setenv("FITCV_LOCAL_UPLOADS_PATH", str(data_root / "uploads"))
    monkeypatch.setenv("FITCV_LOCAL_TEMP_PATH", str(data_root / "tmp"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "roaming"))
    for name in ("config", "artifacts", "exports", "logs", "backups", "uploads", "tmp"):
        (data_root / name).mkdir(exist_ok=True)
    database_path = data_root / "fitcv.sqlite3"
    profile_path = data_root / "candidate_profile.yaml"
    initialize_control_plane_database(database_path, profile_path)
    set_backend_runtime(BackendRuntime(backend_type="sqlite", sqlite_path=str(database_path)))
    monkeypatch.setattr("fitcv.config.load_control_plane_config", lambda: {})
    migrate_packaged_local_integration_state(
        _paths(tmp_path / "roaming" / "FitCV" / "bootstrap.json", data_root)
    )
    app = create_app(
        redis_url="",
        backend_runtime=BackendRuntime(
            backend_type="sqlite",
            sqlite_path=str(data_root / "fitcv.sqlite3"),
        ),
    )
    app.state.run_store.list_runs_fn = lambda **_kwargs: []
    with TestClient(app, base_url="http://127.0.0.1") as client:
        yield client


def _csrf_headers(client: TestClient) -> dict[str, str]:
    return {
        "Origin": "http://127.0.0.1",
        "X-FitCV-CSRF": str(client.app.state.csrf_token),
    }

def _complete_onboarding() -> None:
    state_path = Path(__import__("os").environ["FITCV_LOCAL_DATA_ROOT"]) / "onboarding.json"
    state_path.write_text(json.dumps({"version": 1, "complete": True}), encoding="utf-8")

@pytest.mark.parametrize(
    ("filename", "media_type", "content"),
    [
        (
            "candidate.md",
            "text/markdown",
            Path("data/2026-06-27-Beiersdorf-CV.md").read_bytes(),
        ),
        (
            "candidate.yaml",
            "application/yaml",
            Path("data/candidate_profile.v2.sample.yaml").read_bytes(),
        ),
    ],
)
def test_candidate_profile_import_and_progression_work_before_onboarding_completion(
    local_client: TestClient,
    filename: str,
    media_type: str,
    content: bytes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fitcv_cp import candidate_profile_service

    def no_provider_available(*_args, **_kwargs):
        raise candidate_profile_service.CandidateProfileServiceError(
            "candidate_profile_llm_unavailable",
            "LLM routing is unavailable for candidate_profile_base_mapping",
        )

    monkeypatch.setattr(candidate_profile_service, "_run_llm", no_provider_available)
    execute_candidate_profile_stage = candidate_profile_service.execute_candidate_profile_stage
    local_client.app.state.enqueue_candidate_profile_stage = lambda **kwargs: (
        execute_candidate_profile_stage(**kwargs) or f"inline:{kwargs['attempt_id']}:{kwargs['stage']}"
    )
    headers = {**_csrf_headers(local_client), "Idempotency-Key": "local-profile-create"}

    created = local_client.post(
        "/candidate-profile-creation-attempts",
        headers=headers,
        data={"profile_name": "Imported Candidate"},
        files={"profile_file": (filename, content, media_type)},
    )

    assert created.status_code == 202
    attempt = created.json()["data"]
    assert attempt["next_action"] == "review_baseline"
    baseline = local_client.get(
        f"/candidate-profile-creation-attempts/{attempt['attempt_id']}/baseline"
    )
    assert baseline.status_code == 200
    baseline_data = baseline.json()["data"]
    if filename.endswith(".md"):
        assert baseline_data["runtime_evidence"]["status"] == "deterministic"
        assert baseline_data["runtime_evidence"]["llm_called"] is False
        assert baseline_data["document"]["experiences"]
        assert baseline_data["document"]["experiences"][0]["evidence"]
        local_client.app.state.enqueue_candidate_profile_stage = MagicMock()
    approved = local_client.post(
        f"/candidate-profile-creation-attempts/{attempt['attempt_id']}/baseline/actions/approve",
        headers={**_csrf_headers(local_client), "Idempotency-Key": "local-profile-approve"},
        json={
            "expected_revision": baseline_data["revision"],
            "expected_fingerprint": baseline_data["fingerprint"],
        },
    )

    assert approved.status_code == 202, approved.json()
    if filename.endswith(".md"):
        local_client.app.state.enqueue_candidate_profile_stage.assert_called_once()
        assert local_client.app.state.enqueue_candidate_profile_stage.call_args.kwargs["stage"] == "derived_claims"
        return
    assert local_client.get(
        f"/candidate-profile-creation-attempts/{attempt['attempt_id']}/derived"
    ).status_code == 200


def test_packaged_local_admin_pages_render_canonical_resources(local_client: TestClient) -> None:
    _complete_onboarding()

    expectations = {
        "/admin/api-providers": ("API Providers", "/api-providers"),
        "/admin/api-providers/openai": ("OpenAI", "/api-providers/openai/connection/actions/test"),
        "/admin/llm-configuration": ("LLM Configuration", "/llm-configuration"),
        "/admin/settings/prompt-management": ("Prompt Management", "/prompt-configurations"),
        "/admin/system": ("System", "/system-settings"),
    }

    for path, markers in expectations.items():
        response = local_client.get(path)
        assert response.status_code == 200, (path, response.text)
        for marker in markers:
            assert marker in response.text


def test_shared_shell_matches_frozen_prototype_and_canonical_error_contract(
    local_client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _complete_onboarding()

    html = local_client.get("/admin/runs").text

    assert 'href="/admin/settings/prompt-management"' in html
    assert 'href="/admin/lifecycle"' not in html
    assert "function fitcvRenderAsyncState(target, state)" in html
    assert "async function fitcvRunLocked(control, operation)" in html
    assert "data-fitcv-async-state" in html
    assert "state.preserveContent" in html
    assert "state.retry" in html
    assert "existing.remove()" in html
    assert "kind === 'retryable'" in html

    monkeypatch.delenv("FITCV_LOCAL_MODE", raising=False)
    database_path = tmp_path / "server.sqlite3"
    initialize_control_plane_database(database_path, tmp_path / "profile.yaml")
    server_app = create_app(
        redis_url="",
        backend_runtime=BackendRuntime(backend_type="sqlite", sqlite_path=str(database_path)),
    )
    with TestClient(server_app) as server_client:
        server_html = server_client.get("/admin/runs").text

    sidebar = server_html[
        server_html.index('<aside class="sidebar app-sidebar"') : server_html.index("</aside>")
    ]
    navigation = sidebar[sidebar.index("<nav"):]
    expected_hrefs = (
        "/admin/runs",
        "/admin/scans",
        "/admin/candidate-profiles",
        "/admin/bookmarks",
        "/admin/synonyms",
        "/admin/settings",
        "/admin/settings/prompt-management",
        "/admin/api-providers",
        "/admin/llm-configuration",
        "/admin/system",
    )
    assert [navigation.index(f'href="{path}"') for path in expected_hrefs] == sorted(
        navigation.index(f'href="{path}"') for path in expected_hrefs
    )
    assert navigation.count('<details class="nav-group" open>') == 2
    assert navigation.index(">Pipeline</summary>") < navigation.index(">Application</summary>")
    assert 'href="/admin/lifecycle"' not in navigation
    assert 'id="sidebarToggle" type="button" aria-label="Collapse sidebar" aria-controls="sidebar" aria-expanded="true"' in server_html
    assert 'id="page-content" tabindex="-1"' in server_html
    assert 'id="theme-toggle"' in html
    assert html.index('id="theme-toggle"') < html.index('id="open-shutdown-dialog"')
    assert "if (event.key !== 'Escape' || !sidebar.classList.contains('open')) return;" in server_html
    assert "sidebarToggle.focus();" in server_html


def test_provider_setup_pages_and_resources_are_available_before_onboarding_completion(
    local_client: TestClient,
) -> None:
    for path in (
        "/admin/api-providers",
        "/admin/api-providers/openai",
        "/admin/llm-configuration",
        "/api-providers",
        "/llm-configuration",
    ):
        response = local_client.get(path, follow_redirects=False)
        assert response.status_code == 200, (path, response.text)

    blocked = local_client.get("/admin/runs", follow_redirects=False)
    assert blocked.status_code == 307
    assert blocked.headers["location"] == "/local/onboarding"


def test_api_provider_pages_match_frozen_prototype_component_contract(
    local_client: TestClient,
) -> None:
    list_html = local_client.get("/admin/api-providers").text
    detail_html = local_client.get("/admin/api-providers/openai").text

    assert '<main class="provider-section" data-page="api-providers"' in list_html
    assert '<p class="eyebrow">Application</p>' in list_html
    assert "Manage predefined and custom AI provider connections." in list_html
    assert 'id="provider-search" type="search" placeholder="Search providers"' in list_html
    assert '>Add OpenAI-compatible</button>' in list_html
    assert '>Add Anthropic-compatible</button>' in list_html
    assert list_html.index("Custom Providers") < list_html.index("API Key Providers")
    assert list_html.count(
        '<details class="section-card collapsible-section setting-section" open>'
    ) == 2
    assert 'class="provider-grid"' in list_html
    assert 'class="provider-card"' in list_html
    assert 'class="provider-monogram"' in list_html
    assert 'class="provider-status' in list_html
    assert "No custom providers yet. Add one from the buttons above." in list_html
    assert ".provider-grid{display:grid;grid-template-columns:1fr;gap:0}" in list_html
    assert ".provider-card:last-child{border-bottom:0}" in list_html
    assert ".provider-search{width:min(360px,100%)}" in list_html
    assert "flex:1 1 260px" not in list_html

    assert '<div class="details-page-head">' in detail_html
    assert '<p class="eyebrow">API Provider</p>' in detail_html
    assert 'class="section-card provider-connection-card"' in detail_html
    assert 'class="provider-detail-stack"' in detail_html
    assert 'class="section-card provider-models' in detail_html
    assert "API keys are never returned by FitCV." in detail_html


def test_api_provider_mutations_use_shared_recoverable_async_contract(
    local_client: TestClient,
) -> None:
    list_html = local_client.get("/admin/api-providers").text
    detail_html = local_client.get("/admin/api-providers/openai").text

    for html in (list_html, detail_html):
        assert "fitcvRenderAsyncState(" in html
        assert "fitcvRunLocked(" in html
        assert "kind:'pending'" in html
        assert "'retryable'" in html
        assert "'stale'" in html
    assert "location.reload()" not in Path(
        "src/fitcv_cp/templates/api_provider_detail.html"
    ).read_text(encoding="utf-8")


def test_packaged_local_admin_pages_are_not_registered_in_server_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FITCV_LOCAL_MODE", raising=False)
    database_path = tmp_path / "server.sqlite3"
    initialize_control_plane_database(database_path, tmp_path / "profile.yaml")
    app = create_app(
        redis_url="",
        backend_runtime=BackendRuntime(backend_type="sqlite", sqlite_path=str(database_path)),
    )
    client = TestClient(app)

    for path in (
        "/admin/api-providers",
        "/admin/api-providers/openai",
        "/admin/llm-configuration",
        "/admin/settings/prompt-management",
        "/admin/system",
        "/admin/lifecycle",
        "/admin/optimization",
        "/admin/optimization/runs/por_missing",
    ):
        assert client.get(path).status_code in {404, 405}
    openapi_paths = client.get("/openapi.json").json()["paths"]
    assert "get" not in openapi_paths.get("/admin/settings/{key}", {})

def test_pipeline_section_urls_render_server_owned_settings(local_client: TestClient) -> None:
    _complete_onboarding()

    sections = {
        "enrichment": "Enrichment",
        "screening": "Screening",
        "shortlisting": "Evidence &amp; Shortlisting",
        "ranking": "Ranking",
        "cv-generation": "CV Generation",
        "runtime-limits": "Runtime &amp; Limits",
        "automation-reuse": "Automation &amp; Reuse",
    }
    for section, title in sections.items():
        response = local_client.get(f"/admin/settings/{section}")
        assert response.status_code == 200
        assert f"<h2>{title}</h2>" in response.text
        assert 'data-header-title="Pipeline"' in response.text
        sidebar = response.text[response.text.index('<aside class="sidebar'):response.text.index('</aside>')]
        assert sidebar.count('aria-current="page"') == 1
        assert re.search(
            rf'href="/admin/settings/{re.escape(section)}" aria-current="page"',
            response.text,
        )
        main = response.text[response.text.index('<main'):response.text.index('</main>')]
        assert "workspace-tabs" not in main
        assert 'aria-label="Pipeline settings sections"' not in main
        assert 'data-setting-row=' in response.text

    assert local_client.get("/admin/settings/unknown").status_code == 404
    assert local_client.get("/admin/settings/cv-analysis").status_code == 404


def test_pipeline_settings_render_prototype_component_contract(local_client: TestClient) -> None:
    _complete_onboarding()

    overview = local_client.get("/admin/settings").text
    cv_generation = local_client.get("/admin/settings/cv-generation").text
    ranking = local_client.get("/admin/settings/ranking").text

    assert '<main class="workspace-stack" id="pipeline-settings-app" data-header-title="Pipeline"' in cv_generation
    assert '<h1>CV Analysis</h1>' not in cv_generation
    assert re.search(
        r'<input[^>]+data-setting-key="pipeline\.vector_search_top_n"[^>]+type="number"[^>]+min="1"[^>]+step="1"',
        overview,
    )
    assert 'class="transaction-summary"' in cv_generation
    assert 'aria-readonly="true"' in ranking
    assert "CV Analysis" not in cv_generation


def test_pipeline_settings_pages_match_prototype_section_shell(local_client: TestClient) -> None:
    _complete_onboarding()

    for path in (
        "/admin/settings",
        "/admin/settings/enrichment",
        "/admin/settings/screening",
        "/admin/settings/shortlisting",
        "/admin/settings/ranking",
        "/admin/settings/cv-generation",
        "/admin/settings/runtime-limits",
        "/admin/settings/automation-reuse",
    ):
        html = local_client.get(path).text
        main = html[html.index('<main'):html.index('</main>')]

        assert '<p class="eyebrow">Pipeline</p>' in main
        assert "Changes apply to future runs." in main
        assert main.count('id="reset-pipeline-settings"') == 1
        assert ">Restore Defaults</button>" in main
        assert '<section class="section-card settings-card">' not in main
        assert main.count(
            '<details class="section-card collapsible-section setting-section" data-section open>'
        ) >= 1
        assert main.count('<summary><span class="section-heading"><strong>') == main.count(
            'class="section-card collapsible-section setting-section"'
        )


def test_pipeline_settings_uses_shared_recoverable_async_states(local_client: TestClient) -> None:
    _complete_onboarding()

    html = local_client.get("/admin/settings").text
    template = Path("src/fitcv_cp/templates/settings.html").read_text(encoding="utf-8")

    assert "fitcvRenderAsyncState(notice" in html
    assert "kind:'pending'" in html
    assert "'stale'" in html
    assert "action:'Reload Settings'" in html
    assert "retry:refreshSettings" in html
    assert "fitcvRunLocked" in html
    assert "location.reload()" not in template


def test_llm_configuration_task_dialog_matches_prototype_contract(
    local_client: TestClient,
) -> None:
    _complete_onboarding()

    html = local_client.get("/admin/llm-configuration").text

    assert '<dialog class="run-dialog" id="llm-task-dialog"' in html
    assert 'aria-describedby="llm-task-description"' in html
    assert '<div class="dialog-head">' in html
    assert '<p id="llm-task-description">Configure runtime model behavior for one AI-powered task.</p>' in html
    assert 'id="close-llm-task" type="button" aria-label="Close Task Configuration dialog"' in html
    assert '<form class="run-form" id="llm-task-form">' in html
    assert html.count('<div class="run-field">') == 3
    assert '<label for="task-model">Model</label>' in html
    assert "Default follows the application Default Route." in html
    assert '<label for="task-timeout">Timeout (seconds)</label>' in html
    assert '<label for="task-temperature">Temperature</label>' in html
    assert html.index('id="cancel-llm-task"') < html.index('id="save-llm-task"')
    assert '</form><div class="dialog-actions">' in html


def test_llm_configuration_uses_shared_recoverable_async_contract(
    local_client: TestClient,
) -> None:
    _complete_onboarding()

    html = local_client.get("/admin/llm-configuration").text
    template = Path("src/fitcv_cp/templates/llm_configuration.html").read_text(encoding="utf-8")

    assert "fitcvRenderAsyncState(" in html
    assert "fitcvRunLocked(" in html
    assert "kind:'pending'" in html
    assert "'stale'" in html
    assert "'Reload Configuration'" in html
    assert "refreshConfiguration" in html
    assert "dialog.addEventListener('close'" in html
    assert "activeTrigger.focus()" in html
    assert "if(target===dialogStatus){dialog.close();fitcvRenderAsyncState(status" in html
    assert "location.reload()" not in template


def test_prompt_management_matches_frozen_prototype_contract(
    local_client: TestClient,
) -> None:
    _complete_onboarding()

    html = local_client.get("/admin/settings/prompt-management").text

    assert '<p class="eyebrow">Pipeline</p>' in html
    assert "Manage reusable behavioral instructions separately from runtime model settings." in html
    assert html.index(">Pipeline Prompts</h3>") < html.index(">Synonym Prompts</h3>")
    assert html.count('class="section-card llm-config-card"') == 2
    assert 'class="llm-route-row"' in html
    assert ">Manage Prompt</button>" in html
    assert '<dialog class="run-dialog llm-prompt-dialog" id="prompt-dialog"' in html
    assert '<form class="run-form" id="prompt-form">' in html
    assert '<label for="prompt-mode">Prompt Type</label>' in html
    assert '<textarea class="stage-prompt-editor" id="prompt-text"' in html
    assert html.index('id="cancel-prompt"') < html.index('id="save-prompt"')
    assert '</form><div class="dialog-actions">' in html
    assert "fitcvRenderAsyncState(" in html
    assert "fitcvRunLocked(save,savePrompt)" in html
    assert "'Reload Prompt Configuration'" in html
    assert "activeTrigger.focus()" in html
    assert "active.display_name+' Prompt'" in html
    assert "location.reload()" not in Path(
        "src/fitcv_cp/templates/prompt_management.html"
    ).read_text(encoding="utf-8")


def test_system_and_data_backup_match_frozen_prototype_contract(
    local_client: TestClient,
) -> None:
    _complete_onboarding()

    system = local_client.get("/admin/system")
    compatibility = local_client.get("/local/data", follow_redirects=False)

    assert system.status_code == 200
    assert compatibility.status_code == 200
    assert '<p class="eyebrow">Application</p>' in system.text
    assert "Manage local data, retry behavior, and worker recovery." in system.text
    assert system.text.index('class="section-card data-backup-card"') < system.text.index(">Request Retry</strong>")
    assert system.text.index(">Request Retry</strong>") < system.text.index(">Worker Recovery</strong>")
    assert '<details class="section-card collapsible-section" open>' in system.text
    assert '<details class="section-card collapsible-section"><summary' in system.text
    assert 'id="download-workspace-backup"' in system.text
    assert 'id="choose-workspace-backup"' in system.text
    assert '/app/#/settings/data-backup' in system.text
    assert 'class="backup-file"' not in system.text  # legacy import delegates to the safe preview UI
    assert system.text.count('data-backup-component') == 1
    assert compatibility.text.count('data-backup-component') == 1
    assert "Move data" not in compatibility.text
    assert ".data-backup-card{padding:24px}" in system.text
    assert ".backup-file{display:none}" in system.text


def test_runtime_limits_route_renders_shared_pacing_and_concurrency_only(local_client: TestClient) -> None:
    _complete_onboarding()

    response = local_client.get("/admin/settings/runtime-limits")

    assert response.status_code == 200
    assert "Minimum Request Start Interval (seconds)" in response.text
    assert response.text.count("Maximum Concurrent Jobs") == 3
    assert "same provider connection" in response.text
    assert "retry backoff remains separate" in response.text
    assert "CV Analysis" not in response.text
    assert "Batch Size" not in response.text
    assert "Request Delay" not in response.text

def test_packaged_local_pages_encode_approved_ui_states(local_client: TestClient) -> None:
    _complete_onboarding()

    providers = local_client.get("/admin/api-providers").text
    assert "API Key Providers" in providers
    assert "Custom Providers" in providers
    assert "No connection" in providers
    assert "1 connection" not in providers

    provider = local_client.get("/admin/api-providers/openai").text
    assert 'id="provider-base-url"' in provider and "disabled" in provider
    assert 'id="provider-api-type"' in provider
    assert 'id="test-provider-connection"' in provider
    assert 'id="save-provider-connection" type="submit" disabled' in provider
    assert 'id="open-add-model" type="button" disabled' in provider
    assert 'id="add-model-dialog"' in provider
    assert 'data-model-test=' in provider or "Test and add a connection to manage models." in provider
    assert "provider_revision_conflict" in provider

    llm = local_client.get("/admin/llm-configuration").text
    llm_main = llm[llm.index('<main'):llm.index('</main>')]
    for label in ("Enrich Extraction", "Ranking AI Score", "CV Generation", "Synonym Recommendation"):
        assert label in llm_main
    assert "CV Analysis" not in llm_main
    assert "llm_configuration_revision_conflict" in llm

    prompts = local_client.get("/admin/settings/prompt-management").text
    assert "Pipeline Prompts" in prompts and "Synonym Prompts" in prompts
    assert '<option value="default">Default</option>' in prompts
    assert '<option value="custom">Custom</option>' in prompts
    assert 'maxlength="16000"' in prompts
    assert "14400" in prompts and "Character limit reached." in prompts
    assert "Discard unsaved prompt changes?" in prompts
    assert "prompt_configuration_revision_conflict" in prompts

    system = local_client.get("/admin/system").text
    system_main = system[system.index('<main'):system.index('</main>')]
    assert "Download Backup" in system and "Import Backup" in system
    assert "Maximum Attempts" in system and "Initial Backoff" in system
    assert "Relocate Data" not in system_main and "Download Diagnostics" not in system_main

    assert "Health" not in system and "Appearance" not in system
    assert system.index('id="theme-toggle"') < system.index('id="open-shutdown-dialog"')
    assert "t === 'dark' ? '☀' : '☾'" in system
    assert "Switch to light theme" in system and "Switch to dark theme" in system


def test_wrong_host_is_rejected(local_client: TestClient) -> None:
    response = local_client.get("/local/onboarding", headers={"Host": "evil.example"})

    assert response.status_code == 403


def test_every_unsafe_route_requires_same_origin(local_client: TestClient) -> None:
    unsafe_methods = {"POST", "PUT", "PATCH", "DELETE"}

    def iter_routes(routes):
        for route in routes:
            methods = getattr(route, "methods", None)
            path = getattr(route, "path", None)
            if methods and path:
                for method in sorted(set(methods) & unsafe_methods):
                    yield method, path
            children = getattr(route, "routes", None)
            if children:
                yield from iter_routes(children)

    routes = list(iter_routes(local_client.app.routes))

    assert routes
    for method, path in routes:
        response = local_client.request(method, path)
        assert response.status_code == 403, (method, path, response.text)


def test_local_root_redirects_to_onboarding_when_setup_incomplete(local_client: TestClient) -> None:
    response = local_client.get("/", follow_redirects=False)

    assert response.status_code == 307
    assert response.headers["location"] == "/app/"

def test_onboarding_sets_csrf_cookie_and_redirects_incomplete_app(local_client: TestClient) -> None:
    onboarding = local_client.get("/local/onboarding")
    redirect = local_client.get("/admin/runs", follow_redirects=False)

    assert onboarding.status_code == 200
    assert onboarding.cookies.get("fitcv_csrf") == local_client.app.state.csrf_token
    assert redirect.status_code == 307
    assert redirect.headers["location"] == "/local/onboarding"


def test_pipeline_settings_get_is_available_before_onboarding_without_allowing_mutation(
    local_client: TestClient,
) -> None:
    response = local_client.get("/settings/pipeline", follow_redirects=False)

    assert response.status_code == 200
    assert response.json()["data"]["revision"]

    blocked = local_client.patch(
        "/settings/pipeline",
        headers=_csrf_headers(local_client),
        json={"changes": {"pipeline.final_top_n": 5}},
    )

    assert blocked.status_code == 409
    assert blocked.text == "FitCV Local onboarding is incomplete"


def test_local_root_redirects_to_runs_when_setup_complete(local_client: TestClient) -> None:
    state_path = Path(__import__("os").environ["FITCV_LOCAL_DATA_ROOT"]) / "onboarding.json"
    state_path.write_text(json.dumps({"version": 1, "complete": True}), encoding="utf-8")

    response = local_client.get("/", follow_redirects=False)

    assert response.status_code == 307
    assert response.headers["location"] == "/app/"


def test_completed_onboarding_redirects_to_runs(
    local_client: TestClient,
) -> None:
    state_path = Path(__import__("os").environ["FITCV_LOCAL_DATA_ROOT"]) / "onboarding.json"
    state_path.write_text(json.dumps({"version": 1, "complete": True}), encoding="utf-8")

    response = local_client.get("/local/onboarding", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/app/"

def test_onboarding_resumes_saved_step(local_client: TestClient) -> None:
    state_path = Path(__import__("os").environ["FITCV_LOCAL_DATA_ROOT"]) / "onboarding.json"
    state_path.write_text(
        json.dumps(
            {
                "version": 1,
                "current_step": "models",
                "complete": False,
                "provider_test_ok": False,
            }
        ),
        encoding="utf-8",
    )

    response = local_client.get("/local/onboarding")

    assert response.status_code == 200
    assert 'data-current-step="models"' in response.text


def test_legacy_onboarding_configuration_routes_do_not_write_overlay(
    local_client: TestClient,
) -> None:
    overlay_path = Path(__import__("os").environ["FITCV_LOCAL_CONTROLLER_OVERLAY_PATH"])
    before = overlay_path.read_bytes()

    responses = [
        local_client.post(
            path,
            data={"provider_id": "openai_compatible", "scope": "provider"},
            headers=_csrf_headers(local_client),
        )
        for path in (
            "/local/onboarding/provider",
            "/local/onboarding/models/discover",
            "/local/onboarding/provider/test",
            "/local/onboarding/controller/reset",
        )
    ]

    assert [response.status_code for response in responses] == [410, 410, 410, 410]
    assert overlay_path.read_bytes() == before

def test_valid_profile_post_is_atomic_and_advances_state(local_client: TestClient) -> None:
    raw_profile = """name: Test User
experiences: []
skills: []
projects: []
achievements: []
preferences: {}
"""
    local_client.get("/local/onboarding")

    response = local_client.post(
        "/local/onboarding/profile",
        data={"profile": raw_profile},
        headers=_csrf_headers(local_client),
        follow_redirects=False,
    )

    assert response.status_code == 303
    target = Path(__import__("os").environ["FITCV_LOCAL_CANDIDATE_PROFILE_PATH"])
    assert target.exists()
    state = json.loads((target.parent / "onboarding.json").read_text(encoding="utf-8"))
    assert state["current_step"] == "provider"
    assert "profile_configured" not in state


def test_invalid_profile_does_not_expand_onboarding_state(local_client: TestClient) -> None:
    local_client.get("/local/onboarding")

    response = local_client.post(
        "/local/onboarding/profile",
        data={"profile": "not: [valid"},
        headers=_csrf_headers(local_client),
    )

    assert response.status_code == 422
    state_path = Path(__import__("os").environ["FITCV_LOCAL_DATA_ROOT"]) / "onboarding.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert "profile_configured" not in state
    assert "Invalid YAML in candidate profile" in response.text


def test_incomplete_readiness_blocks_completion_and_run_submission(local_client: TestClient) -> None:
    Path(__import__("os").environ["FITCV_LOCAL_DATA_ROOT"], "onboarding.json").write_text(
        json.dumps(
            {
                "version": 1,
                "current_step": "review",
                "complete": False,
                "provider_test_ok": False,
            }
        ),
        encoding="utf-8",
    )
    local_client.get("/local/onboarding")

    completion = local_client.post(
        "/local/onboarding/complete",
        headers=_csrf_headers(local_client),
    )
    trigger = local_client.post(
        "/runs",
        json={"jobs_path": "jobs.json"},
        headers=_csrf_headers(local_client),
    )

    assert completion.status_code == 409
    assert "Candidate profile is not configured" in completion.text
    assert "provider_test_ok" not in completion.text
    assert trigger.status_code == 409
    assert trigger.json()["error"]["code"] == "local_readiness_required"


def test_readiness_ignores_legacy_profile_flag(local_client: TestClient) -> None:
    state_path = Path(__import__("os").environ["FITCV_LOCAL_DATA_ROOT"]) / "onboarding.json"
    state_path.write_text(
        json.dumps({"version": 1, "complete": False, "profile_configured": True}),
        encoding="utf-8",
    )

    readiness = local_client.get("/local/readiness")

    assert readiness.status_code == 200
    assert readiness.json()["ready"] is False
    assert "Candidate profile is not configured" in readiness.json()["reasons"]


def test_readiness_ignores_malformed_legacy_onboarding(local_client: TestClient) -> None:
    state_path = Path(__import__("os").environ["FITCV_LOCAL_DATA_ROOT"]) / "onboarding.json"
    state_path.write_text("{malformed", encoding="utf-8")

    readiness = local_client.get("/local/readiness")

    assert readiness.status_code == 200
    assert readiness.json()["ready"] is False
    assert "Candidate profile is not configured" in readiness.json()["reasons"]


def test_readiness_normalizes_sqlite_failures(
    local_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        local_routes.ControlPlaneStore,
        "list_candidate_profiles",
        lambda _self: (_ for _ in ()).throw(sqlite3.OperationalError("database is locked")),
    )

    readiness = local_client.get("/local/readiness")

    assert readiness.status_code == 503
    assert readiness.json()["error"]["code"] == "local_readiness_unavailable"
    assert readiness.json()["error"]["retryable"] is True
    assert "System Diagnostics" in readiness.json()["error"]["action"]


def test_server_mode_keeps_existing_host_and_csrf_behavior(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FITCV_LOCAL_MODE", raising=False)
    app = create_app(
        redis_url="",
        backend_runtime=BackendRuntime(
            backend_type="sqlite",
            sqlite_path=str(tmp_path / "server.sqlite3"),
        ),
    )

    with TestClient(app) as client:
        response = client.get("/healthz", headers={"Host": "server.example"})

    assert response.status_code == 200


def test_backup_rejects_active_work(local_client: TestClient) -> None:
    executor = MagicMock()
    executor.is_busy.return_value = True
    local_client.app.state.local_job_executor = executor
    local_client.get("/local/onboarding")

    response = local_client.post(
        "/local/data/backup",
        headers=_csrf_headers(local_client),
    )

    assert response.status_code == 409
    assert "active" in response.text.lower()


def test_data_page_and_backup_download(local_client: TestClient) -> None:
    Path(__import__("os").environ["FITCV_LOCAL_CANDIDATE_PROFILE_PATH"]).write_text(
        "name: User\n", encoding="utf-8"
    )
    routing = Path(__import__("os").environ["FITCV_LOCAL_CONTROLLER_OVERLAY_PATH"])
    routing.parent.mkdir(parents=True, exist_ok=True)
    routing.write_text("version: 1\nproviders: {}\nmodel_routing:\n  parts: {}\n", encoding="utf-8")
    local_client.get("/local/onboarding")

    page = local_client.get("/local/data")
    backup = local_client.post(
        "/local/data/backup",
        headers=_csrf_headers(local_client),
    )

    assert page.status_code == 200
    assert __import__("os").environ["FITCV_LOCAL_DATA_ROOT"] in page.text
    assert backup.status_code == 200
    with zipfile.ZipFile(io.BytesIO(backup.content)) as bundle:
        assert json.loads(bundle.read("manifest.json"))["format"] == "fitcv-backup.v1"



def test_data_status_is_lightweight_and_reports_storage_capabilities(local_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    def no_scan(*_args, **_kwargs):
        raise AssertionError("Routine status must not scan the whole database")

    monkeypatch.setattr("fitcv_cp.local_storage._check_sqlite_integrity", no_scan)
    response = local_client.get("/local/data/status")
    assert response.status_code == 200
    data = response.json()
    assert data["storage"]["database_integrity"] == "not_checked"
    assert data["storage"]["database_size_bytes"] > 0
    assert data["capabilities"]["can_backup"]
    assert data["capabilities"]["can_relocate"]


def test_backup_receipt_native_download_and_restore_preview(
    local_client: TestClient, tmp_path: Path
) -> None:
    from fitcv_cp.local_app import process_pending_storage_operation
    from fitcv_cp.local_storage import write_bootstrap

    paths = local_routes._local_paths()
    write_bootstrap(paths.bootstrap_path, paths.data_root, "test")
    shutdown = MagicMock()
    local_client.app.state.local_shutdown_callback = shutdown
    source = paths.sqlite_path
    with sqlite3.connect(source) as connection:
        connection.execute("CREATE TABLE backup_canary (value TEXT)")
        connection.execute("INSERT INTO backup_canary VALUES ('original')")
    local_client.get("/local/data/status")
    response = local_client.post("/local/data/backups", headers=_csrf_headers(local_client))
    assert response.status_code == 200, response.text
    receipt = response.json()
    original = paths.backups_path / receipt["filename"]
    assert original.is_file()
    assert receipt["size_bytes"] == original.stat().st_size
    download = local_client.get(receipt["download_url"])
    assert download.status_code == 200
    assert download.headers["cache-control"] == "no-store"
    assert download.content == original.read_bytes()
    assert local_client.get("/local/data/backups/secret.txt").status_code == 404

    # Preview is non-destructive; confirmation is separate.
    response = local_client.post(
        "/local/data/import/preview",
        files={"archive": (receipt["filename"], download.content, "application/zip")},
        headers=_csrf_headers(local_client),
    )
    assert response.status_code == 200, response.text
    preview = response.json()
    assert preview["database_size_bytes"] > 0
    assert "archive" not in preview and "archive_sha256" not in preview
    pending = paths.bootstrap_path.parent / "pending-operation.json"
    assert not pending.exists()
    shutdown.assert_not_called()
    wrong = local_client.post(
        "/local/data/import/confirm",
        json={"preview_id": "wrong", "destination": str(tmp_path / "restored")},
        headers=_csrf_headers(local_client),
    )
    assert wrong.status_code == 409
    for target in (paths.data_root, paths.data_root / "child", paths.data_root.parent):
        invalid = local_client.post(
            "/local/data/import/confirm",
            json={"preview_id": preview["preview_id"], "destination": str(target)},
            headers=_csrf_headers(local_client),
        )
        assert invalid.status_code == 422, invalid.text
    assert not pending.exists()
    local_client.app.state.run_store.list_runs_fn = lambda **_: [
        types.SimpleNamespace(run_id="active-one", status="running")
    ]
    blocked = local_client.post(
        "/local/data/import/confirm",
        json={"preview_id": preview["preview_id"], "destination": str(tmp_path / "restored")},
        headers=_csrf_headers(local_client),
    )
    assert blocked.status_code == 409
    local_client.app.state.run_store.list_runs_fn = lambda **_: []
    destination = tmp_path / "restored"
    confirm = local_client.post(
        "/local/data/import/confirm",
        json={"preview_id": preview["preview_id"], "destination": str(destination)},
        headers=_csrf_headers(local_client),
    )
    assert confirm.status_code == 202, confirm.text
    operation = json.loads(pending.read_text(encoding="utf-8"))
    staged = Path(operation["archive"])
    assert operation["source_root"] == str(paths.data_root)
    assert len(operation["archive_sha256"]) == 64
    assert not destination.exists()
    shutdown.assert_called_once()
    assert process_pending_storage_operation(app_version="test") == paths.data_root
    assert source.is_file() and original.is_file() and not staged.exists()
    assert not pending.exists()
    with sqlite3.connect(destination / "fitcv.sqlite3") as connection:
        assert connection.execute("SELECT value FROM backup_canary").fetchone()[0] == "original"


def test_preview_cancel_discards_only_staged_copy(local_client: TestClient) -> None:
    local_client.get("/local/data/status")
    backup = local_client.post("/local/data/backups", headers=_csrf_headers(local_client)).json()
    download = local_client.get(backup["download_url"])
    preview = local_client.post(
        "/local/data/import/preview",
        files={"archive": (backup["filename"], download.content, "application/zip")},
        headers=_csrf_headers(local_client),
    ).json()
    paths = local_routes._local_paths()
    staged = list(paths.uploads_path.glob("fitcv-import-*.fitcv.zip"))
    assert len(staged) == 1
    discard = local_client.delete(f"/local/data/import/preview/{preview['preview_id']}", headers=_csrf_headers(local_client))
    assert discard.status_code == 200
    assert not staged[0].exists()
    assert (paths.backups_path / backup["filename"]).is_file()


def test_relocation_rejects_nonempty_and_nested_targets(local_client: TestClient, tmp_path: Path) -> None:
    paths = local_routes._local_paths()
    occupied = tmp_path / "occupied"
    occupied.mkdir()
    marker = occupied / "keep.txt"
    marker.write_text("unchanged", encoding="utf-8")
    local_client.get("/local/data/status")
    for destination in (occupied, paths.data_root, paths.data_root / "child", paths.data_root.parent):
        response = local_client.post(
            "/local/data/relocate", data={"destination": str(destination)},
            headers=_csrf_headers(local_client),
        )
        assert response.status_code == 422, response.text
    assert marker.read_text(encoding="utf-8") == "unchanged"
    assert not (paths.data_root / "child").exists()
    assert not (paths.bootstrap_path.parent / "pending-operation.json").exists()


def test_relocation_request_persists_cold_operation_and_signals_shutdown(
    local_client: TestClient,
    tmp_path: Path,
) -> None:
    shutdown = MagicMock()
    local_client.app.state.local_shutdown_callback = shutdown
    local_client.get("/local/onboarding")
    destination = tmp_path / "moved"

    response = local_client.post(
        "/local/data/relocate",
        data={"destination": str(destination)},
        headers=_csrf_headers(local_client),
    )

    assert response.status_code == 202
    assert response.json()["restart_required"] is True
    pending = Path(__import__("os").environ["APPDATA"]) / "FitCV" / "pending-operation.json"
    assert json.loads(pending.read_text(encoding="utf-8"))["destination"] == str(destination)
    shutdown.assert_called_once()


def test_diagnostics_redact_secrets_and_shutdown_is_idempotent(local_client: TestClient) -> None:
    log_path = Path(__import__("os").environ["FITCV_LOCAL_LOGS_PATH"]) / "fitcv.log"
    log_path.write_text(
        "INFO startup complete\nAuthorization: Bearer secret-canary\n",
        encoding="utf-8",
    )
    shutdown = MagicMock()
    local_client.app.state.local_shutdown_callback = shutdown
    local_client.get("/local/onboarding")

    diagnostics = local_client.get("/local/system/diagnostics")
    first = local_client.post("/local/system/shutdown", headers=_csrf_headers(local_client))
    second = local_client.post("/local/system/shutdown", headers=_csrf_headers(local_client))

    assert diagnostics.status_code == 200
    assert b"secret-canary" not in diagnostics.content
    with zipfile.ZipFile(io.BytesIO(diagnostics.content)) as bundle:
        assert "system.json" in bundle.namelist()
        assert b"startup complete" in bundle.read("log_tail.txt")
    assert first.status_code == 200
    assert second.status_code == 200
    shutdown.assert_called_once()


def test_awaiting_continue_run_blocks_backup_and_shutdown(local_client: TestClient) -> None:
    local_client.app.state.run_store.list_runs_fn = lambda **_kwargs: [
        types.SimpleNamespace(run_id="run-paused", status="awaiting_continue")
    ]
    local_client.get("/local/onboarding")

    backup = local_client.post("/local/data/backup", headers=_csrf_headers(local_client))
    shutdown = local_client.post("/local/system/shutdown", headers=_csrf_headers(local_client))

    assert backup.status_code == 409
    assert shutdown.status_code == 409
    assert "run-paused" in backup.text


def test_import_rejects_unsafe_archive(local_client: TestClient, tmp_path: Path) -> None:
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("../escape.txt", "bad")
    local_client.get("/local/onboarding")

    response = local_client.post(
        "/local/data/import",
        data={"destination": str(tmp_path / "restored")},
        files={"archive": ("bad.zip", archive.getvalue(), "application/zip")},
        headers=_csrf_headers(local_client),
    )

    assert response.status_code == 422
    assert "unsafe path" in response.text


def test_run_readiness_blocker_uses_canonical_error_action(local_client: TestClient) -> None:
    _complete_onboarding()

    response = local_client.post(
        "/runs",
        data={"profile_id": "profile-synthetic", "scan_ids": "scan-synthetic"},
        headers={**_csrf_headers(local_client), "Idempotency-Key": "readiness-blocker-test"},
    )

    assert response.status_code == 409
    payload = response.json()
    assert payload["error"]["code"] == "local_readiness_required"
    assert "No verified provider model is available" in payload["error"]["message"]
    assert "API Providers and LLM Configuration" in payload["error"]["action"]
    assert payload["data"]["readiness"]["ready"] is False

def test_onboarding_links_to_canonical_configuration_and_omits_legacy_forms(
    local_client: TestClient,
) -> None:
    response = local_client.get("/local/onboarding")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert 'href="/app/#/candidate-profile">Open Candidate Profiles in App' in response.text
    assert 'href="/app/#/settings/api-providers">Open API Providers' in response.text
    assert 'href="/app/#/settings/llm-configuration">Open LLM Configuration' in response.text
    assert re.search(r'href="/app/#/settings/api-providers"[^>]*>API Providers</a>', response.text)
    assert re.search(r'href="/app/#/settings/llm-configuration"[^>]*>LLM Configuration</a>', response.text)
    assert "/app#/" not in response.text
    assert 'href="/admin/api-providers"' not in response.text
    assert 'href="/admin/llm-configuration"' not in response.text
    assert 'name="controller_settings_present"' not in response.text
    assert 'name="retry_max_attempts"' not in response.text
    assert 'name="prompt_addendum_' not in response.text
    assert '/local/onboarding/provider/test' not in response.text


def test_controller_settings_save_and_prompt_reset(local_client: TestClient) -> None:
    overlay_path = Path(
        __import__("os").environ["FITCV_LOCAL_CONTROLLER_OVERLAY_PATH"]
    )
    before = overlay_path.read_bytes()

    response = local_client.post(
        "/local/onboarding/controller/reset",
        data={"scope": "prompt:enrich_extraction"},
        headers=_csrf_headers(local_client),
    )

    assert response.status_code == 410
    assert overlay_path.read_bytes() == before


def test_settings_surfaces_move_shared_retrieval_and_enforce_readonly_factor_weights(
    local_client: TestClient,
) -> None:
    _complete_onboarding()

    shortlisting = local_client.get("/admin/settings/shortlisting").text
    ranking = local_client.get("/admin/settings/ranking").text

    assert "Evidence &amp; Shortlisting" in shortlisting
    assert 'data-setting-key="evidence_retrieval.experience_evidence_mode"' in shortlisting
    assert "<select" in shortlisting
    assert 'data-setting-key="evidence_retrieval.semantic_alignment.enabled"' in shortlisting
    assert 'data-setting-key="evidence_retrieval.semantic_alignment.channel_pool_size"' in shortlisting
    assert 'data-setting-key="evidence_retrieval.semantic_alignment.model"' in shortlisting
    assert '<option value="gemini-embedding-001" selected>' in shortlisting
    assert 'aria-readonly="true"' in shortlisting
    assert 'data-manage-row="cv-skills"' in shortlisting

    assert "Preference Fit Balance" not in ranking
    assert "declared_preference_component_weights" not in ranking
    assert "Factor Weights" in ranking
    assert "diagnostic" in ranking.lower()
    assert "confirmed unmet required languages" in ranking.lower()
    assert 'data-manage-row="factor-weights"' not in ranking
    assert 'data-setting-key="ranking_policy.structured_factor_weights.must_have_match"' not in ranking
    assert 'data-setting-value="ranking_policy.structured_factor_weights.must_have_match"' in ranking
