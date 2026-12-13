from __future__ import annotations

import pytest


def test_dev_server_connects_shutdown_route_to_uvicorn_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    import uvicorn
    from fitcv_cp import dev_server

    class FakeServer:
        should_exit = False

        def run(self) -> None:
            callback = dev_server.app.state.local_shutdown_callback
            callback()

    server = FakeServer()
    monkeypatch.setattr(uvicorn, "Config", lambda *_args, **_kwargs: object())
    monkeypatch.setattr(uvicorn, "Server", lambda _config: server)
    monkeypatch.setattr(dev_server.app.state, "local_shutdown_callback", None, raising=False)

    dev_server.run("127.0.0.1", 8123)

    assert server.should_exit is True
