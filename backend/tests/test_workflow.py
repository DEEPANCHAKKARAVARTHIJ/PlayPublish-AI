from fastapi.testclient import TestClient

from backend.database.db import Base, engine
from backend.main import app


def setup_function() -> None:
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)


def test_mock_workflow_persists_checkpoint_and_requires_approval() -> None:
    with TestClient(app) as client:
        created = client.post(
            "/api/v1/applications",
            json={
                "name": "Sample game",
                "repository_url": "https://github.com/example/sample-game",
            },
        )
        assert created.status_code == 201
        app_id = created.json()["id"]

        started = client.post(
            f"/api/v1/applications/{app_id}/workflows/mock-publish",
            json={
                "idempotency_key": "sample-run-0001",
            },
        )
        assert started.status_code == 202
        workflow = started.json()
        assert workflow["status"] == "waiting_approval"
        assert len(workflow["steps"]) == 4
        assert workflow["approvals"][0]["status"] == "pending"

        approval = workflow["approvals"][0]
        decision = client.post(
            f"/api/v1/workflows/{workflow['id']}/approvals/{approval['id']}",
            json={"approved": False, "decided_by": "tester"},
        )
        assert decision.status_code == 200
        assert decision.json()["status"] == "failed"


def test_idempotency_key_returns_existing_workflow() -> None:
    with TestClient(app) as client:
        app_id = client.post(
            "/api/v1/applications",
            json={
                "name": "Sample game",
                "repository_url": "https://github.com/example/sample-game",
            },
        ).json()["id"]
        url = f"/api/v1/applications/{app_id}/workflows/mock-publish"
        payload = {"idempotency_key": "idempotent-run-001"}
        first = client.post(url, json=payload).json()
        second = client.post(url, json=payload).json()
        assert first["id"] == second["id"]
