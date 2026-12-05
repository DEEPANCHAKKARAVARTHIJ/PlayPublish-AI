"""Phase 10 dashboard aggregation endpoints: real data only, no secrets."""

from __future__ import annotations

from pydantic import SecretStr

from backend.database.models import SigningProfile
from backend.settings import settings
from backend.tests.orchestration_support import orch  # noqa: F401 - pytest fixture


def test_overview_reports_real_counts_with_navigation_links(orch):  # noqa: F811
    env = orch
    env.client.post(
        f"{env.base}/orchestration/prepare-release", headers=env.headers, json={"execution_mode": "simulated"}
    )
    env.engine.run_until_idle()
    overview = env.client.get("/api/v1/overview", headers=env.headers)
    assert overview.status_code == 200, overview.text
    body = overview.json()
    assert body["applications"] == {"total": 1, "simulated": 1, "real": 0, "link": "#/applications"}
    assert body["workflows"]["active"] == 1
    assert body["approvals"]["workflow_pending"] >= 3
    assert body["builds"]["real_android_acceptance"] == "unverified"
    assert body["publishing"]["live_publishing_verified"] is False
    assert {item["label"] for item in body["workers"]} >= {"Orchestration", "Analysis"}
    assert body["recent_activity"], "activity comes from persistent records"
    for section in ("applications", "workflows", "builds", "approvals", "compliance", "publishing"):
        assert body[section]["link"].startswith("#/")


def test_application_summaries_distinguish_simulated_applications(orch):  # noqa: F811
    env = orch
    env.client.post(
        "/api/v1/applications",
        headers=env.headers,
        json={"name": "Real Game", "repository_url": "https://github.com/example/real-game"},
    )
    summaries = env.client.get("/api/v1/applications/summaries", headers=env.headers)
    assert summaries.status_code == 200, summaries.text
    by_name = {item["name"]: item for item in summaries.json()}
    assert by_name["Fixture Safari"]["simulated"] is True
    assert by_name["Real Game"]["simulated"] is False
    assert by_name["Real Game"]["analysis"]["status"] == "not_started"
    single = env.client.get(f"{env.base}/summary", headers=env.headers).json()
    assert single["id"] == env.app_id and single["release_readiness"] == "not_started"


def test_environment_readiness_never_exposes_secrets_or_key_paths(orch, monkeypatch):  # noqa: F811
    env = orch
    monkeypatch.setattr(settings, "openai_api_key", SecretStr("sk-test-very-secret-value-0001"))
    monkeypatch.setattr(settings, "ai_mode", "openai")
    with env.factory() as db:
        db.add(SigningProfile(
            application_id=env.app_id, name="upload", key_alias="upload",
            store_password_env="STORE_PASS", key_password_env="KEY_PASS",
            keystore_path="/secret/keys/upload-private.jks", test_only=False,
        ))
        db.commit()
    response = env.client.get("/api/v1/environment/readiness", headers=env.headers)
    assert response.status_code == 200
    text = response.text
    assert "sk-test-very-secret-value-0001" not in text
    assert "upload-private.jks" not in text and "/secret/keys" not in text
    items = {item["id"]: item for item in response.json()["items"]}
    assert set(items) >= {
        "github", "java", "android_sdk", "docker", "build_worker", "validator", "signing", "adb",
        "emulator", "playwright", "openai", "google_play", "storage", "database", "workers",
    }
    assert all(item["state"] in {"not_configured", "configured", "tested", "independently_verified"} for item in items.values())
    assert not any(item["state"] == "independently_verified" for item in items.values())
    assert items["openai"]["state"] == "configured"
    assert items["database"]["state"] == "tested"
    assert all(item["instructions"] for item in items.values())


def test_activity_feed_filters_searches_and_exports_sanitized_records(orch):  # noqa: F811
    env = orch
    env.client.post(
        f"{env.base}/orchestration/prepare-release", headers=env.headers, json={"execution_mode": "simulated"}
    )
    env.engine.run_until_idle()
    feed = env.client.get("/api/v1/activity", headers=env.headers).json()
    categories = {item["category"] for item in feed["records"]}
    assert {"workflow", "agent", "application"} <= categories
    agents = env.client.get("/api/v1/activity?category=agent", headers=env.headers).json()["records"]
    assert agents and all(item["category"] == "agent" for item in agents)
    searched = env.client.get("/api/v1/activity?q=android_analyzer", headers=env.headers).json()["records"]
    assert searched and all("android_analyzer" in (item["summary"] + item["kind"]) for item in searched)
    assert env.client.get("/api/v1/activity?category=bogus", headers=env.headers).status_code == 422
    exported = env.client.get("/api/v1/activity/export?format=json", headers=env.headers)
    assert exported.status_code == 200 and "attachment" in exported.headers["content-disposition"]
    assert exported.json()["records"]
    text = env.client.get("/api/v1/activity/export?format=text", headers=env.headers)
    assert text.status_code == 200 and "Sanitized PlayPublish AI audit export" in text.text
    assert "test-only-password" not in exported.text + text.text
