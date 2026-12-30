"""
@meta
type: test
scope: unit
domain: admin_ui
covers:
  - local dev script behavior for the control plane
excludes:
  - shell execution outside test doubles
tags:
  - fast
  - ci-safe
"""

import json
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[2]


def test_windows_local_dev_scripts_exist_and_use_simple_worker() -> None:
    expected_scripts = [
        "start_web.ps1",
        "start_worker.ps1",
        "stop_fitcv.ps1",
    ]

    for script_name in expected_scripts:
        script_path = REPO_ROOT / script_name
        assert script_path.exists(), f"Missing helper script: {script_name}"

    worker_script = (REPO_ROOT / "start_worker.ps1").read_text(encoding="utf-8")
    web_script = (REPO_ROOT / "start_web.ps1").read_text(encoding="utf-8")
    dev_script = (REPO_ROOT / "start_fitcv_dev.ps1").read_text(encoding="utf-8")

    assert ".venv\\Scripts\\python.exe" in web_script
    assert 'FITCV_LOCAL_MODE -eq "1"' in web_script
    assert 'FITCV_CP_INLINE_EXECUTION = "1"' in web_script
    assert '$env:FITCV_LOCAL_MODE = "1"' in dev_script
    assert '$env:FITCV_CP_INLINE_EXECUTION = "1"' in dev_script
    assert "job-project-worker-1" in web_script
    assert "SimpleWorker" in worker_script
    assert "fitcv_cp.queue" in worker_script
    assert ".venv\\Scripts\\python.exe" in worker_script
    assert "job-project-worker-1" in worker_script


def test_frontend_vite_scripts_use_package_entrypoint_without_npm_bin_shim() -> None:
    package = json.loads((REPO_ROOT / "frontend" / "package.json").read_text(encoding="utf-8"))
    vite_entrypoint = "node ./node_modules/vite/bin/vite.js"

    assert package["scripts"]["dev"] == vite_entrypoint
    assert package["scripts"]["build"] == f"{vite_entrypoint} build"
    assert package["scripts"]["preview"] == f"{vite_entrypoint} preview"


def test_stop_script_avoids_powershell_reserved_pid_variable() -> None:
    stop_script = (REPO_ROOT / "stop_fitcv.ps1").read_text(encoding="utf-8")

    assert "foreach ($listenerPid in $listenerPids)" in stop_script
    assert "Stop-Process -Id $ProcessId -Force" in stop_script
    assert "foreach ($pid in" not in stop_script.lower()


def test_stop_script_uses_configured_ports_and_never_kills_unowned_listeners() -> None:
    stop_script = (REPO_ROOT / "stop_fitcv.ps1").read_text(encoding="utf-8")

    assert 'config\\dev-server.json' in stop_script
    assert "backendPort" in stop_script
    assert "frontendPort" in stop_script
    assert "Win32_Process" in stop_script
    assert "CommandLine" in stop_script
    assert "ParentProcessId" in stop_script
    assert "Test-CommandLineHasExactPath" in stop_script
    assert r"-m\s+fitcv_cp\.dev_server" in stop_script
    assert "fitcv_cp\\.queue|rq worker" in stop_script
    assert "CloseMainWindow" in stop_script
    assert "WaitForExit" in stop_script
    assert "-Force" in stop_script
    assert "Test-FitCVProcessOwnership" in stop_script
    assert "if (Test-FitCVProcessOwnership ([int]$listenerPid)) {\n            Stop-OwnedProcess ([int]$listenerPid)\n        } else {" in stop_script
    assert "ShutdownTimeoutSeconds -gt 30" in stop_script
    assert "-LocalPort 8000" not in stop_script


def test_dev_launcher_checks_listener_ownership_before_starting_and_cleans_up_safely() -> None:
    dev_script = (REPO_ROOT / "start_fitcv_dev.ps1").read_text(encoding="utf-8")

    assert "Test-FitCVListenerOwnership" in dev_script
    assert "CloseMainWindow" in dev_script
    assert "WaitForExit" in dev_script
    assert "Test-FitCVProcessOwnership" in dev_script
    assert "HealthTimeoutSeconds" in dev_script
    assert "frontendPort" in dev_script


def test_local_dev_documentation_describes_listener_ownership_and_readiness() -> None:
    docs = (REPO_ROOT / "docs" / "fitcv-control-plane-setup.md").read_text(encoding="utf-8")

    assert "unrelated or unverifiable listener" in docs.lower()
    assert "graceful" in docs.lower()
    assert "bounded" in docs.lower()
    assert "/healthz" in docs
    assert "configured ports" in docs.lower()


def test_dev_launcher_tracks_vite_process_directly() -> None:
    dev_script = (REPO_ROOT / "start_fitcv_dev.ps1").read_text(encoding="utf-8")

    assert 'Start-Process -FilePath "node.exe"' in dev_script
    assert 'node_modules\\vite\\bin\\vite.js' in dev_script
    assert 'Start-Process -FilePath "npm.cmd"' not in dev_script


def test_vite_entrypoint_is_defined_in_launcher_script_scope() -> None:
    dev_script = (REPO_ROOT / "start_fitcv_dev.ps1").read_text(encoding="utf-8")
    script_scope = dev_script.split("function Test-FitCVProcessOwnership", 1)[0]

    assert '$expectedViteEntrypoint = Join-Path $frontendRoot "node_modules\\vite\\bin\\vite.js"' in script_scope


def test_backend_ownership_accepts_repo_launcher_with_venv_or_path_python() -> None:
    dev_script = (REPO_ROOT / "start_fitcv_dev.ps1").read_text(encoding="utf-8")
    stop_script = (REPO_ROOT / "stop_fitcv.ps1").read_text(encoding="utf-8")

    for script in (dev_script, stop_script):
        assert "ParentProcessId" in script
        assert "Test-CommandLineHasExactPath" in script
        assert r"-m\s+fitcv_cp\.dev_server" in script
        assert "start_web.ps1" in script


def test_dev_launcher_quotes_paths_and_matches_exact_vite_entrypoint() -> None:
    dev_script = (REPO_ROOT / "start_fitcv_dev.ps1").read_text(encoding="utf-8")
    stop_script = (REPO_ROOT / "stop_fitcv.ps1").read_text(encoding="utf-8")

    assert '"-File",' in dev_script
    assert '''('"{0}"' -f $webScript)''' in dev_script
    assert '''('"{0}"' -f $expectedViteEntrypoint)''' in dev_script
    for script in (dev_script, stop_script):
        assert "expectedViteEntrypoint" in script
        assert "IndexOf($quotedPath, [StringComparison]::OrdinalIgnoreCase)" in script
        assert "$repoRoot" not in script


def test_backend_shutdown_uses_healthz_csrf_cookie_and_leaves_active_work_running() -> None:
    dev_script = (REPO_ROOT / "start_fitcv_dev.ps1").read_text(encoding="utf-8")
    stop_script = (REPO_ROOT / "stop_fitcv.ps1").read_text(encoding="utf-8")

    for script in (dev_script, stop_script):
        assert '"$apiOrigin/healthz"' in script
        assert "SessionVariable" in script
        assert '"$apiOrigin/local/system/shutdown"' in script
        assert "WebSession" in script
        assert "Origin" in script
        assert "409" in script
        assert "shutdown was rejected" in script.lower()
        assert "WaitForExit" in script
        assert "Test-FitCVProcessOwnership" in script
        assert "Stop-Process -Id" in script
        assert script.index("WaitForExit") < script.rindex("Stop-Process -Id")

    dev_rejection = dev_script.split('if ($shutdownResult -eq "rejected") {', 1)[1]
    assert '$backendShutdownRejected = $true' in dev_rejection
    assert 'if (-not $backendShutdownRejected) { Stop-ChildProcess $backend }' in dev_script
    stop_rejection = stop_script.split('if ($shutdownResult -eq "rejected") {', 1)[1].split('} else {', 1)[0]
    assert "leaving PID $ProcessId running" in stop_rejection
    assert "return" in stop_rejection
    assert "Stop-Process" not in stop_rejection


def test_local_dev_documentation_describes_api_shutdown_and_active_work_rejection() -> None:
    docs = (REPO_ROOT / "docs" / "fitcv-control-plane-setup.md").read_text(encoding="utf-8")

    assert "/local/system/shutdown" in docs
    assert "active work" in docs.lower()
    assert "CSRF" in docs
    assert "rejected" in docs.lower()


"""
@meta
type: test
scope: unit
domain: admin_ui
covers:
  - local dev script behavior for the control plane
excludes:
  - shell execution outside test doubles
tags:
  - fast
  - ci-safe
"""

def test_dev_launcher_allows_cold_storage_operation_time():
    script = (Path(__file__).resolve().parents[2] / "start_fitcv_dev.ps1").read_text(encoding="utf-8")
    assert '"FitCV\\pending-operation.json"' in script
    assert '[Math]::Max($HealthTimeoutSeconds, 1800)' in script
    assert 'FitCV stopped for a storage operation' in script
