param(
    [int]$ShutdownTimeoutSeconds = 5
)

$ErrorActionPreference = "Stop"
if ($ShutdownTimeoutSeconds -lt 1 -or $ShutdownTimeoutSeconds -gt 30) {
    throw "ShutdownTimeoutSeconds must be between 1 and 30."
}
$root = (Resolve-Path $PSScriptRoot).Path
$frontendRoot = Join-Path $root "frontend"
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
    $parent = Get-FitCVProcess ([int]$process.ParentProcessId)
    $parentCommand = if ($parent) { [string]$parent.CommandLine } else { "" }
    $backendLauncher = Join-Path $root "start_web.ps1"
    $workerLauncher = Join-Path $root "start_worker.ps1"
    $expectedViteEntrypoint = Join-Path $frontendRoot "node_modules\vite\bin\vite.js"
    $backendCommand = $process.CommandLine -match '-m\s+fitcv_cp\.dev_server(?:\s|$)'
    $workerCommand = $process.CommandLine -match 'SimpleWorker|fitcv_cp\.queue|rq worker'
    $startedByBackendLauncher = Test-CommandLineHasExactPath $parentCommand $backendLauncher
    $startedByWorkerLauncher = Test-CommandLineHasExactPath $parentCommand $workerLauncher
    $isViteCommand = Test-CommandLineHasExactPath $process.CommandLine $expectedViteEntrypoint
    return ($backendCommand -and $startedByBackendLauncher) -or
        ($workerCommand -and ($startedByWorkerLauncher -or (Test-CommandLineHasExactPath $process.CommandLine $workerLauncher))) -or
        $isViteCommand
}

function Test-CommandLineHasExactPath([string]$CommandLine, [string]$Path) {
    if ([string]::IsNullOrWhiteSpace($CommandLine) -or [string]::IsNullOrWhiteSpace($Path)) { return $false }
    $quotedPath = '"{0}"' -f [IO.Path]::GetFullPath($Path)
    return $CommandLine.IndexOf($quotedPath, [StringComparison]::OrdinalIgnoreCase) -ge 0
}

function Test-FitCVBackendProcess([int]$ProcessId) {
    $process = Get-FitCVProcess $ProcessId
    return $null -ne $process -and
        $process.CommandLine -match '-m\s+fitcv_cp\.dev_server(?:\s|$)' -and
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
        $_.CommandLine -match '-m\s+fitcv_cp\.dev_server(?:\s|$)|SimpleWorker|fitcv_cp\.queue|rq worker'
    }
foreach ($process in $repoProcesses) {
    Stop-OwnedProcess ([int]$process.ProcessId)
}

Write-Host "Stopped positively identified local FitCV web/worker processes if any were running."
