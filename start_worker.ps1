param(
    [string]$RedisUrl = "",
    [switch]$AllowDockerWorker
)

$ErrorActionPreference = "Stop"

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
    throw "Docker worker 'job-project-worker-1' is running. Stop it before using local start_worker.ps1, or use a fully Docker-based setup."
}

$pythonExe = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $pythonExe)) { $pythonExe = "python" }

$env:PYTHONPATH = "src"
$env:REDIS_URL = $RedisUrl

Write-Host "Starting FitCV SimpleWorker"
Write-Host "Backend: sqlite"

& $pythonExe -c "import os; import fitcv_cp.queue; from rq import SimpleWorker; fitcv_cp.queue.run_simple_worker(os.environ['REDIS_URL'], worker_cls=SimpleWorker)"

