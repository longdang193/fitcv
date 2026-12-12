from fastapi.testclient import TestClient

from fitcv_cp.app import create_app
from fitcv_cp.backend_runtime import set_backend_runtime


def test_rating_and_optimization_actions_are_not_exposed(monkeypatch) -> None:
    monkeypatch.setenv("FITCV_CP_INLINE_EXECUTION", "1")
    set_backend_runtime(None)

    with TestClient(create_app(redis_url="redis://localhost:6379/0")) as client:
        responses = [
            client.put(
                "/runs/run-1/jobs/job-1/interest",
                json={"rating": 5, "rating_contract_revision": "application-interest-v1"},
            ),
            client.delete("/runs/run-1/jobs/job-1/interest"),
            client.get("/personalization"),
            client.patch("/personalization", json={"ranking_mode": "baseline"}),
            client.get("/personalization/optimization"),
            client.post("/personalization/optimization/candidate", json={}),
            client.post(
                "/personalization/optimization/candidates/snapshot-1/activate",
                json={},
            ),
            client.get("/admin/optimization"),
            client.post("/admin/runs/run-1/decision-feedback/job-1", data={"rating": "5"}),
        ]

    assert [response.status_code for response in responses] == [404] * len(responses)
