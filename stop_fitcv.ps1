param(
    [int]$ShutdownTimeoutSeconds = 5
)

$ErrorActionPreference = "Stop"
if ($ShutdownTimeoutSeconds -lt 1 -or $ShutdownTimeoutSeconds -gt 30) {
    throw "ShutdownTimeoutSeconds must be between 1 and 30."
}
$root = (Resolve-Path $PSScriptRoot).Path
$repoRoot = [regex]::Escape($root)
$configPath = Join-Path $root "config\dev-server.json"
$config = Get-Content -LiteralPath $configPath -Raw | ConvertFrom-Json
$ports = @([int]$config.backendPort, [int]$config.frontendPort) | Select-Object -Unique
$apiOrigin = "http://127.0.0.1:$([int]$config.backendPort)"

function Get-FitCVProcess([int]$ProcessId) {
    return Get-CimInstance Win32_Process -Filter "ProcessId = $ProcessId" -ErrorAction SilentlyContinue
}

function Test-FitCVProcessOwnership([int]$ProcessId) {
    $process = Get-FitCVProcess $ProcessId
    if ($null -eq $process -or [string]::IsNullOrWhiteSpace($process.CommandLine)) { return $false }
    $isBackendCommand = $process.CommandLine -match '-m\s+uvicorn\s+fitcv_cp\.main:app'
    $expectedPython = [IO.Path]::GetFullPath((Join-Path $root ".venv\Scripts\python.exe"))
    $isRepoPython = -not [string]::IsNullOrWhiteSpace([string]$process.ExecutablePath) -and
        [string]::Equals(
            [IO.Path]::GetFullPath([string]$process.ExecutablePath),
            $expectedPython,
            [StringComparison]::OrdinalIgnoreCase
        )
    if ($isBackendCommand -and $isRepoPython) { return $true }
    return ($process.CommandLine -match $repoRoot) -and
        ($process.CommandLine -match 'vite\.js|start_web\.ps1|start_fitcv_dev\.ps1|SimpleWorker|fitcv_cp\.queue|rq worker')
}

function Test-FitCVBackendProcess([int]$ProcessId) {
    $process = Get-FitCVProcess $ProcessId
    return $null -ne $process -and
        $process.CommandLine -match '-m\s+uvicorn\s+fitcv_cp\.main:app' -and
        (Test-FitCVProcessOwnership $ProcessId)
}

function Request-FitCVBackendShutdown {
    try {
        Invoke-WebRequest -Uri "$apiOrigin/healthz" -Method Get -UseBasicParsing `
            -TimeoutSec 2 -SessionVariable fitcvSession | Out-Null
        Invoke-WebRequest -Uri "$apiOrigin/local/system/shutdown" -Method Post `
            -UseBasicParsing -TimeoutSec 3 -WebSession $fitcvSession `
            -Headers @{ Origin = $apiOrigin } | Out-Null
        return "requested"
    } catch {
        $statusCode = 0
        if ($_.Exception.Response -and $_.Exception.Response.StatusCode) {
            $statusCode = [int]$_.Exception.Response.StatusCode
        }
        if ($statusCode -eq 409) { return "rejected" }
        return "unavailable"
    }
}

function Stop-OwnedProcess([int]$ProcessId) {
    if (-not (Test-FitCVProcessOwnership $ProcessId)) { return }
    $process = Get-Process -Id $ProcessId -ErrorAction SilentlyContinue
    if ($null -eq $process) { return }
    if (Test-FitCVBackendProcess $ProcessId) {
        $shutdownResult = Request-FitCVBackendShutdown
        if ($shutdownResult -eq "rejected") {
            Write-Warning "FitCV backend shutdown was rejected because active work remains; leaving PID $ProcessId running."
            return
        }
    } else {
        try { [void]$process.CloseMainWindow() } catch { }
    }
    try { [void]$process.WaitForExit($ShutdownTimeoutSeconds * 1000) } catch { }
    if (-not (Test-FitCVProcessOwnership $ProcessId)) { return }
    Stop-Process -Id $ProcessId -Force -ErrorAction SilentlyContinue
}

foreach ($port in $ports) {
    $listenerPids = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue |
        Select-Object -ExpandProperty OwningProcess -Unique
    foreach ($listenerPid in $listenerPids) {
        if (Test-FitCVProcessOwnership ([int]$listenerPid)) {
            Stop-OwnedProcess ([int]$listenerPid)
        } else {
            Write-Warning "Port $port is owned by an unrelated or unverifiable process (PID $listenerPid); leaving it running."
        }
    }
}

$repoProcesses = Get-CimInstance Win32_Process |
    Where-Object {
        $_.CommandLine -match $repoRoot -and
        $_.CommandLine -match 'fitcv_cp\.main:app|SimpleWorker|fitcv_cp\.queue|rq worker'
    }
foreach ($process in $repoProcesses) {
    Stop-OwnedProcess ([int]$process.ProcessId)
}

Write-Host "Stopped positively identified local FitCV web/worker processes if any were running."
