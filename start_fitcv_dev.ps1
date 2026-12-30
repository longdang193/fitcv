param(
    [int]$HealthTimeoutSeconds = 30
)

$ErrorActionPreference = "Stop"

$root = (Resolve-Path $PSScriptRoot).Path
$configPath = Join-Path $root "config\dev-server.json"
$frontendRoot = Join-Path $root "frontend"
$expectedViteEntrypoint = Join-Path $frontendRoot "node_modules\vite\bin\vite.js"
$webScript = Join-Path $root "start_web.ps1"
$bootstrapPath = Join-Path $env:APPDATA "FitCV\bootstrap.json"
$pendingStoragePath = Join-Path $env:APPDATA "FitCV\pending-operation.json"
$backend = $null
$frontend = $null
$apiOrigin = $null

function Test-PortAvailable([int]$Port) {
    return -not (Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue)
}

function Test-FitCVProcessOwnership([int]$ProcessId) {
    $process = Get-CimInstance Win32_Process -Filter "ProcessId = $ProcessId" -ErrorAction SilentlyContinue
    if ($null -eq $process -or [string]::IsNullOrWhiteSpace($process.CommandLine)) { return $false }
    $parent = Get-CimInstance Win32_Process -Filter "ProcessId = $($process.ParentProcessId)" -ErrorAction SilentlyContinue
    $parentCommand = if ($parent) { [string]$parent.CommandLine } else { "" }
    $backendLauncher = Join-Path $root "start_web.ps1"
    $backendCommand = $process.CommandLine -match '-m\s+fitcv_cp\.dev_server(?:\s|$)'
    $startedByBackendLauncher = Test-CommandLineHasExactPath $parentCommand $backendLauncher
    $isViteCommand = Test-CommandLineHasExactPath $process.CommandLine $expectedViteEntrypoint
    return ($backendCommand -and $startedByBackendLauncher) -or $isViteCommand
}

function Test-CommandLineHasExactPath([string]$CommandLine, [string]$Path) {
    if ([string]::IsNullOrWhiteSpace($CommandLine) -or [string]::IsNullOrWhiteSpace($Path)) { return $false }
    $quotedPath = '"{0}"' -f [IO.Path]::GetFullPath($Path)
    return $CommandLine.IndexOf($quotedPath, [StringComparison]::OrdinalIgnoreCase) -ge 0
}

function Test-FitCVListenerOwnership([int]$Port) {
    $listenerPids = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue |
        Select-Object -ExpandProperty OwningProcess -Unique
    foreach ($listenerPid in $listenerPids) {
        if (-not (Test-FitCVProcessOwnership ([int]$listenerPid))) { return $false }
    }
    return $true
}

function Test-FitCVBackendProcess([int]$ProcessId) {
    $process = Get-CimInstance Win32_Process -Filter "ProcessId = $ProcessId" -ErrorAction SilentlyContinue
    return $null -ne $process -and
        $process.CommandLine -match '-m\s+fitcv_cp\.dev_server(?:\s|$)' -and
        (Test-FitCVProcessOwnership $ProcessId)
}

function Stop-ChildProcess($Process) {
    if (-not $Process) { return }
    try { $Process.Refresh() } catch { return }
    if ($Process.HasExited -or -not (Test-FitCVProcessOwnership ([int]$Process.Id))) { return }
    try { [void]$Process.CloseMainWindow() } catch { }
    try { [void]$Process.WaitForExit(5000) } catch { }
    if ($Process.HasExited -or -not (Test-FitCVProcessOwnership ([int]$Process.Id))) { return }
    Stop-Process -Id $Process.Id -Force -ErrorAction SilentlyContinue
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

function Stop-FitCVBackendListener([int]$Port) {
    $listenerPids = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue |
        Select-Object -ExpandProperty OwningProcess -Unique
    foreach ($listenerPid in $listenerPids) {
        if (-not (Test-FitCVBackendProcess ([int]$listenerPid))) { continue }
        $process = Get-Process -Id ([int]$listenerPid) -ErrorAction SilentlyContinue
        if ($null -eq $process) { continue }
        try { [void]$process.WaitForExit(5000) } catch { }
        if (Test-FitCVBackendProcess ([int]$listenerPid)) {
            Stop-Process -Id ([int]$listenerPid) -Force -ErrorAction SilentlyContinue
        }
    }
}

$config = Get-Content -LiteralPath $configPath -Raw | ConvertFrom-Json
$bootstrap = if (Test-Path -LiteralPath $bootstrapPath) {
    Get-Content -LiteralPath $bootstrapPath -Raw | ConvertFrom-Json
} else {
    $null
}
if ($null -eq $bootstrap -or [string]::IsNullOrWhiteSpace([string]$bootstrap.data_root)) {
    throw "FitCV Local bootstrap missing or invalid: $bootstrapPath"
}
# Cold storage operations may copy and verify multi-gigabyte SQLite files
# before the API can serve /healthz. The normal startup deadline is too short.
if (Test-Path -LiteralPath $pendingStoragePath) {
    $pending = Get-Content -LiteralPath $pendingStoragePath -Raw | ConvertFrom-Json
    if ($pending.operation -in @("relocate", "import")) {
        $HealthTimeoutSeconds = [Math]::Max($HealthTimeoutSeconds, 1800)
        Write-Host "Applying pending FitCV storage operation; startup may take several minutes."
    }
}
$env:FITCV_LOCAL_MODE = "1"
$env:FITCV_CP_INLINE_EXECUTION = "1"
$hostName = [string]$config.host
$backendPort = [int]$config.backendPort
$frontendPort = [int]$config.frontendPort
if ([string]::IsNullOrWhiteSpace($hostName) -or $backendPort -notin 1..65535 -or $frontendPort -notin 1..65535) {
    throw "Invalid FitCV dev-server config: $configPath"
}
$apiOrigin = "http://${hostName}:$backendPort"

if (-not (Test-PortAvailable $backendPort)) {
    if (-not (Test-FitCVListenerOwnership $backendPort)) {
        throw "Backend port $backendPort is occupied by a process that is not positively identified as FitCV; it was left running."
    }
    throw "FitCV backend port $backendPort is already in use. Stop existing FitCV processes or use the existing app."
}
if (-not (Test-PortAvailable $frontendPort)) {
    if (-not (Test-FitCVListenerOwnership $frontendPort)) {
        throw "Frontend port $frontendPort is occupied by a process that is not positively identified as FitCV; it was left running."
    }
    throw "FitCV frontend port $frontendPort is already in use. Stop existing Vite processes or use the existing app."
}

try {
    $backend = Start-Process -FilePath "powershell.exe" -ArgumentList @(
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        ('"{0}"' -f $webScript),
        "-Port",
        $backendPort
    ) -WorkingDirectory $root -WindowStyle Hidden -PassThru

    $deadline = [DateTime]::UtcNow.AddSeconds($HealthTimeoutSeconds)
    $healthy = $false
    $lastError = "no response"
    while ([DateTime]::UtcNow -lt $deadline) {
        if ($backend.HasExited) {
            throw "FitCV backend exited before /healthz. Run .\start_web.ps1 directly for startup diagnostics."
        }
        try {
            $health = Invoke-WebRequest -Uri "$apiOrigin/healthz" -UseBasicParsing -TimeoutSec 2
            if ($health.StatusCode -eq 200) {
                $healthy = $true
                break
            }
            $lastError = "HTTP $($health.StatusCode)"
        } catch {
            $lastError = $_.Exception.Message
        }
        Start-Sleep -Milliseconds 250
    }
    if (-not $healthy) {
        throw "FitCV backend failed /healthz within $HealthTimeoutSeconds seconds: $lastError"
    }

    $frontend = Start-Process -FilePath "node.exe" -ArgumentList @(
        ('"{0}"' -f $expectedViteEntrypoint),
        "--host",
        $hostName,
        "--port",
        $frontendPort
    ) -WorkingDirectory $frontendRoot -WindowStyle Hidden -PassThru

    Write-Host "FitCV backend: $apiOrigin"
    Write-Host "FitCV app: http://${hostName}:$frontendPort/app/#/overview"
    Write-Host "Press Ctrl+C to stop both processes."
    while (-not $backend.HasExited -and -not $frontend.HasExited) {
        Start-Sleep -Seconds 1
    }
    if ($backend.HasExited) {
        if (Test-Path -LiteralPath $pendingStoragePath) {
            $pending = Get-Content -LiteralPath $pendingStoragePath -Raw | ConvertFrom-Json
            if ($pending.operation -in @("relocate", "import")) {
                Write-Host "FitCV stopped for a storage operation. Run this launcher again to finish."
                return
            }
        }
        throw "FitCV backend stopped unexpectedly."
    }
    throw "FitCV frontend stopped unexpectedly."
} finally {
    Stop-ChildProcess $frontend
    $backendShutdownRejected = $false
    if ($backend -and -not $backend.HasExited -and
        (Test-FitCVProcessOwnership ([int]$backend.Id))) {
        $shutdownResult = Request-FitCVBackendShutdown
        if ($shutdownResult -eq "rejected") {
            $backendShutdownRejected = $true
            Write-Warning "FitCV backend shutdown was rejected because active work remains; leaving it running."
        } else {
            if ($shutdownResult -eq "requested") { [void]$backend.WaitForExit(5000) }
            Stop-FitCVBackendListener $backendPort
        }
    }
    if (-not $backendShutdownRejected) { Stop-ChildProcess $backend }
}
