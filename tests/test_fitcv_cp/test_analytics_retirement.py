from fastapi.testclient import TestClient

from fitcv_cp.app import create_app
from fitcv_cp.backend_runtime import set_backend_runtime


def test_analytics_dashboard_endpoints_are_not_exposed(monkeypatch) -> None:
    monkeypatch.setenv("FITCV_CP_INLINE_EXECUTION", "1")
    set_backend_runtime(None)

    with TestClient(create_app(redis_url="redis://localhost:6379/0")) as client:
        metrics = client.get("/analytics/semantic-metrics")
        trace = client.get("/analytics/trace/posting-id")

    assert metrics.status_code == 404
    assert trace.status_code == 404
