"""Development entry point that connects the local shutdown route to Uvicorn."""

from __future__ import annotations

import argparse
import logging
import os
import time
from pathlib import Path
from collections.abc import Sequence

import uvicorn

# Importing the ASGI application eagerly would activate the *old* bootstrap
# before an accepted cold move/restore is applied. Keep module import
# compatibility for tests and library callers; CLI prepares storage first.
if __name__ != "__main__":
    from fitcv_cp.main import app
else:
    app = None


def _prepare_cli_app():
    from fitcv_cp.env_defaults import load_dotenv_defaults
    from fitcv_cp.local_storage import (
        default_pending_operation_path, is_local_mode, load_bootstrap,
        load_pending_operation, write_bootstrap,
    )
    from fitcv_cp.local_app import LOCAL_APP_VERSION, process_pending_storage_operation

    load_dotenv_defaults()
    previous_root = None
    storage_notice = None
    if is_local_mode():
        pending_path = default_pending_operation_path()
        pending = load_pending_operation(pending_path)
        bootstrap_path = Path(os.environ["APPDATA"]) / "FitCV" / "bootstrap.json"
        original = load_bootstrap(bootstrap_path)
        try:
            previous_root = process_pending_storage_operation(app_version=LOCAL_APP_VERSION)
        except Exception as exc:
            # The source was never overwritten. Preserve the failed operation
            # for diagnosis instead of repeatedly failing every dev restart.
            if not original or not pending or pending["operation"] not in {"relocate", "import"}:
                raise
            write_bootstrap(bootstrap_path, Path(str(original["data_root"])), LOCAL_APP_VERSION)
            if pending_path.exists():
                pending_path.rename(pending_path.with_name(f"pending-operation.failed-{time.time_ns()}.json"))
            storage_notice = "The scheduled workspace operation failed. Your previous workspace is still active. Review the destination and try again."
            logging.getLogger(__name__).warning("Local workspace operation failed: %s", type(exc).__name__)
    try:
        from fitcv_cp.main import app as application
    except Exception:
        if previous_root is not None:
            write_bootstrap(Path(os.environ["APPDATA"]) / "FitCV" / "bootstrap.json",
                            previous_root, LOCAL_APP_VERSION)
        raise
    application.state.local_storage_notice = storage_notice
    return application, previous_root


def run(host: str, port: int) -> None:
    global app
    previous_root = None
    if app is None:
        app, previous_root = _prepare_cli_app()
    if getattr(app.state, "local_mode", False):
        from fitcv_cp.local_app import get_local_job_executor
        app.state.local_job_executor = get_local_job_executor()
    server = uvicorn.Server(uvicorn.Config(app, host=host, port=port))

    def request_shutdown() -> None:
        server.should_exit = True

    app.state.local_shutdown_callback = request_shutdown
    try:
        server.run()
    finally:
        if previous_root is not None and not getattr(server, "started", False):
            from fitcv_cp.local_storage import write_bootstrap
            from fitcv_cp.local_app import LOCAL_APP_VERSION
            write_bootstrap(Path(os.environ["APPDATA"]) / "FitCV" / "bootstrap.json",
                            previous_root, LOCAL_APP_VERSION)



def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Run the FitCV development API server")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8000)
    arguments = parser.parse_args(argv)
    run(arguments.host, arguments.port)


if __name__ == "__main__":
    main()
