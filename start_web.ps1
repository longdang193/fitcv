param(
    [string]$RedisUrl = "",
    [int]$Port = 0,
    [switch]$AllowDockerWorker
)

$ErrorActionPreference = "Stop"

if ($Port -eq 0) {
    $devServerConfigPath = Join-Path $PSScriptRoot "config\dev-server.json"
    $Port = [int](Get-Content -LiteralPath $devServerConfigPath -Raw | ConvertFrom-Json).backendPort
}

if (-not $RedisUrl) { $RedisUrl = $env:REDIS_URL }
if (-not $RedisUrl) { $RedisUrl = "redis://:myredissecret@localhost:6379/0" }

$dockerWorkerRunning = $false
try {
    $dockerWorkerRunning = [bool](
        docker ps --filter "name=job-project-worker-1" --filter "status=running" --format "{{.Names}}"
    )
} catch {
    $dockerWorkerRunning = $false
}

if ($dockerWorkerRunning -and -not $AllowDockerWorker) {
    throw "Docker worker 'job-project-worker-1' is running. Stop it before using local start_web.ps1, or use a fully Docker-based setup."
}

$pythonExe = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $pythonExe)) { $pythonExe = "python" }

$env:PYTHONPATH = "src"
$env:REDIS_URL = $RedisUrl
if ($env:FITCV_LOCAL_MODE -eq "1") { $env:FITCV_CP_INLINE_EXECUTION = "1" }

Write-Host "Starting FitCV web server on port $Port"
Write-Host "Backend: sqlite"

& $pythonExe -m fitcv_cp.dev_server --host 0.0.0.0 --port $Port

