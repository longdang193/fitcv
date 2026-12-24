# FitCV Admin Control Plane Setup

FitCV Local is primary non-technical path. Docker and Redis/RQ remain optional
developer/server deployment modes.

## FitCV Local

### Install And Launch

1. Run `FitCV-Local-<version>-Technical-Preview-Setup.exe`.
2. Launch **FitCV Local** from Start menu.
3. Browser opens local onboarding or `/app`.

No terminal, repository checkout, Python, Git, Docker, Redis, worker, or manual
`.env` setup is required. Current unsigned artifact is Technical Preview.

### Onboarding

Choose local fixed-disk data folder, review candidate profile, then configure:

- provider: OpenAI, OpenAI-compatible, or 9router
- API root
- auth mode: required, optional, or none
- wire API: Responses or Chat Completions
- API key when required
- default model and optional task-specific models

Use **Discover models** and **Test provider**. Run submission remains blocked
until readiness passes. API keys are stored in Windows Credential Manager.

### Data And Backup

Default data root is `%LOCALAPPDATA%\FitCV\data`. Open **Data & Backup** to:

- inspect data root, database path/size/integrity, and last backup
- download validated `fitcv-backup.v1` ZIP
- move data through cold relocation and restart
- import validated backup into selected restore folder and restart

Import and relocation reject UNC/network/removable/relative/non-writable paths,
active work, unsafe ZIP members, checksum mismatch, incompatible schema, failed
SQLite integrity, and insufficient free space. Source data remains retained.

### Diagnostics And Shutdown

Open **System** to download redacted diagnostics or shut application down.
Shutdown requires confirmation and is rejected during active work. Accepted
shutdown renders stopped page, closes local server, and exits process.

If storage cannot open, recovery page preserves existing data and asks user to
restore folder availability/write access before relaunch.

## Developer / Server Mode

Use one source deployment mode at a time.

### Local Source Mode

`start_web.ps1` is backend-only and defaults to Redis/RQ queue mode:

```powershell
.\start_web.ps1
```

Start Redis and `start_worker.ps1` before submitting queued runs. For full
source-mode UI and inline execution, install frontend dependencies
(`Push-Location frontend; npm ci; Pop-Location`) and run:

```powershell
.\start_fitcv_dev.ps1
```

`start_fitcv_dev.ps1` reads the FitCV Local bootstrap at
`%APPDATA%\FitCV\bootstrap.json`; launch FitCV Local once first if that file is
missing. The browser URLs are `http://127.0.0.1:8000` for backend checks and
`http://127.0.0.1:5173` for Vite.

For a linked Git worktree that does not contain its own `.env`, explicitly set
`$env:FITCV_DOTENV_PATH = 'C:\path\to\trusted-checkout\.env'` before launching
web or worker processes. This loads missing process environment values from that
file instead of the current directory's `.env`, without copying secrets or
searching parent directories. Existing environment values take precedence. For
Gemini embeddings, use Settings > Embedding Configuration to save and test the
API key. Managed runs and their connection test use the saved key; environment
credentials are reserved for direct backend tests/CLI use. Missing credentials
cause a visible lexical fallback. Configure the key in the UI before running.

The launcher reads backend and frontend ports from `config/dev-server.json` and
waits for the backend `/healthz` response before starting Vite or printing the
app URL. It refuses to start when either configured port is occupied; an
unrelated or unverifiable listener is never terminated. `stop_fitcv.ps1`
checks those same configured ports and stops only listeners whose exact Vite
entry point or backend launcher parent identifies this checkout. The backend
check follows the tracked `start_web.ps1` parent, so both repository virtualenv
Python and PATH-resolved Python are recognized without accepting a sibling
checkout with a similar name. It also stops matching local worker processes. Shutdown requests
graceful backend stop through the local API, waits up to five seconds, then
rechecks process ownership before using force-stop as a fallback after a bounded
wait of up to five seconds. Processes
that cannot be positively identified are left running; inspect the reported PID
and resolve the port conflict manually before relaunching. The source server
runs through `python -m fitcv_cp.dev_server`, which connects the shutdown endpoint to
Uvicorn's graceful exit flag. Shutdown gets
the CSRF cookie from `/healthz` and posts to `/local/system/shutdown`; if that
request is rejected because active work remains, the backend is left running
and the stopping script reports the rejection.

If packaged startup fails before `/healthz` is ready, no runtime URL is
published, the browser is not opened, and the launcher exits with a failure
status. Settings writes that hit a recognized SQLite disk error return a
retryable storage error and leave database-family recovery to the local runtime.

FitCV Local acquires its primary-instance mutex before initializing the
control-plane database. Startup creates a missing database or applies supported
migrations, then recovers global process-event journals before packaged
compatibility setup, abandoned-attempt reconciliation, or HTTP readiness. The
same startup boundary is safe to call from both the Local wrapper and ASGI
lifespan. Unsupported or newer schemas and failed migrations stop startup
without admitting work or modifying the existing database. If startup reports
an incompatible schema, stop using that database with this build and follow the
reported recovery or migration path before retrying. Routine API and worker
operations perform only the compatibility check.

For intentional Redis/RQ mode:

```powershell
docker compose up -d redis
.\start_web.ps1
.\start_worker.ps1
```

Open `http://localhost:8000/app/#/runs` for current UI, or
`http://localhost:8000/admin/runs` for legacy server-rendered UI.

Stop source processes:

```powershell
.\stop_fitcv.ps1
```

### Docker Mode

Run from checkout or worktree whose files should build:

```powershell
docker compose up -d --build redis web worker
```

Open `http://localhost:8000/admin/runs`.

Do not pass Windows host paths into container-triggered runs. Use paths mounted
inside container or upload/paste input through UI.

### Developer LLM Credential

Set repo-local ignored `.env`:

```dotenv
FITCV_LLM_API_KEY=replace_me
```

Provider, model, base URL, wire API, and timeout remain owned by
`config/runtime/control_plane.yaml`. Restart web and worker after credential
change.

## Verify Setup

### UI And Health

```powershell
Invoke-WebRequest http://localhost:8000/healthz -UseBasicParsing
```

Then open `/admin/runs` and trigger small test run.

### Queued Run Troubleshooting

- FitCV Local: another packaged job may be active; wait for completion.
- Source inline mode: inspect web logs.
- Redis/RQ mode: verify Redis reachable and worker running.
- Docker mode: inspect `docker compose logs web --tail 50` and
  `docker compose logs worker --tail 50`.

Use `start_worker.ps1`; do not start raw `rq worker` on Windows.

### Missing Credential

- FitCV Local: reopen onboarding, save API key, and rerun provider test.
- Developer/server mode: set `FITCV_LLM_API_KEY`, then restart web/worker.

### Missing Config In Docker

Run Docker command from intended checkout and rebuild:

```powershell
docker compose down
docker compose up -d --build redis web worker
```

## Key Files

| File | Purpose |
|---|---|
| `src/fitcv_cp/local_app.py` | single-instance packaged launcher and executor |
| `src/fitcv_cp/local_storage.py` | user data, backup, restore, and relocation |
| `src/fitcv_cp/local_setup.py` | provider/model validation and narrow overlay |
| `src/fitcv_cp/local_credentials.py` | OS credential storage |
| `src/fitcv_cp/local_routes.py` | onboarding, data, diagnostics, and shutdown UI |
| `packaging/windows/fitcv-local.spec` | PyInstaller onedir bundle |
| `packaging/windows/FitCV.iss` | per-user Windows installer |
| `start_web.ps1` | source FastAPI startup |
| `start_worker.ps1` | source Windows-safe RQ worker |
| `docker-compose.yml` | server `redis`, `web`, and `worker` services |

## Local run diagnostics

Run events, artifacts, and console logs are persisted locally. External telemetry export has been removed. Legacy exporter environment variables are ignored; remove them from your local configuration when convenient. Historical delivery records remain readable, but are never retried.
