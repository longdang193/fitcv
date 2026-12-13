"""Development entry point that connects the local shutdown route to Uvicorn."""

from __future__ import annotations

import argparse
from collections.abc import Sequence

import uvicorn

from fitcv_cp.main import app


def run(host: str, port: int) -> None:
    server = uvicorn.Server(uvicorn.Config(app, host=host, port=port))

    def request_shutdown() -> None:
        server.should_exit = True

    app.state.local_shutdown_callback = request_shutdown
    server.run()


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Run the FitCV development API server")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8000)
    arguments = parser.parse_args(argv)
    run(arguments.host, arguments.port)


if __name__ == "__main__":
    main()
