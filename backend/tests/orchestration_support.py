"""Shared helpers for orchestration tests (not collected as tests)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from backend.compliance import DATA_CATEGORIES
from backend.main import create_app
from backend.orchestration.engine import OrchestrationEngine
from backend.settings import settings

ZERO_POLL = {
    "waiting_external": 0,
    "waiting_approval": 0,
    "waiting_developer_input": 0,
    "unknown_external_outcome": 0,
}
SECRET = "test-only-orchestration-secret-long-enough-01"
PASSWORD = "test-only-password"


def configure(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(settings, "orchestration_storage_dir", str(tmp_path / "orchestration"))
    monkeypatch.setattr(settings, "creative_asset_dir", str(tmp_path / "assets"))
    monkeypatch.setattr(settings, "build_artifact_dir", str(tmp_path / "builds"))
    monkeypatch.setattr(settings, "orchestration_min_free_disk_mb", 0)
    monkeypatch.setattr(settings, "ai_mode", "mock")


def make_app(db_path):
    return create_app(
        database_url=f"sqlite:///{db_path.as_posix()}",
        auth_username="developer",
        auth_password=PASSWORD,
        auth_secret=SECRET,
        start_analysis_worker=False,
    )


def login(client) -> dict:
    token = client.post(
        "/api/v1/auth/login", json={"username": "developer", "password": PASSWORD}
    ).json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


def engine_for(app, worker_id: str | None = None) -> OrchestrationEngine:
    return OrchestrationEngine(app.state.session_factory, worker_id=worker_id, poll_seconds=ZERO_POLL)


@pytest.fixture
def orch(tmp_path, monkeypatch):
    configure(tmp_path, monkeypatch)
    db_path = tmp_path / "orchestration.db"
    app = make_app(db_path)
    with TestClient(app) as client:
        headers = login(client)
        application = client.post(
            "/api/v1/applications",
            headers=headers,
            json={
                "name": "Fixture Safari",
                "repository_url": "https://github.com/example/fixture",
                "simulated": True,
            },
        ).json()
        yield SimpleNamespace(
            app=app,
            client=client,
            headers=headers,
            app_id=application["id"],
            base=f"/api/v1/applications/{application['id']}",
            factory=app.state.session_factory,
            engine=engine_for(app, "engine-a"),
            db_path=db_path,
            tmp=tmp_path,
        )


def run_detail(env, run_id: str) -> dict:
    response = env.client.get(f"{env.base}/orchestration/runs/{run_id}", headers=env.headers)
    assert response.status_code == 200, response.text
    return response.json()


def steps(detail: dict) -> dict[str, dict]:
    return {item["key"]: item for item in detail["steps"]}


def approve_listings(env, detail: dict) -> None:
    for ref in steps(detail)["generate_listing"]["outputs"]:
        if not ref["valid"]:
            continue
        response = env.client.post(
            f"{env.base}/store-listing/versions/{ref['ref_id']}/approve",
            headers=env.headers,
            json={"content_sha256": ref["sha256"], "acknowledge_warnings": True},
        )
        assert response.status_code == 200, response.text


def approve_assets(env, detail: dict) -> None:
    for ref in steps(detail)["generate_creative_assets"]["outputs"]:
        if not ref["valid"]:
            continue
        response = env.client.post(f"{env.base}/assets/{ref['ref_id']}/approve", headers=env.headers)
        assert response.status_code == 200, response.text


def complete_compliance(env, report_id: str, monkeypatch) -> dict:
    """Act as the developer: answer every questionnaire, confirm facts, verify policy hosting."""
    base = f"{env.base}/compliance/{report_id}"
    no_category = {"collection": "no", "sharing": "no", "purposes": [], "optional_or_required": "not_applicable"}
    answers = {
        "data_safety": {
            "data_categories": dict.fromkeys(DATA_CATEGORIES, no_category),
            "encryption_in_transit": "unknown",
            "deletion_request": "unknown",
            "human_reviewed": True,
            "third_party_sdk_behavior": "Developer reviewed: Compose UI only, no data collection SDKs.",
        },
        "target_audience": {
            "intended_age_groups": ["13_15", "16_17", "18_plus"],
            "child_directed": False,
            "mixed_audience": False,
            "educational": "no",
            "ads_sdk_restrictions": "not_applicable",
            "parental_controls": "not_applicable",
            "external_links": "no",
            "purchases": "no",
            "user_generated_content": "no",
            "owner_confirmed": True,
        },
        "content_rating": {
            key: "no"
            for key in (
                "violence", "fear_or_horror", "sexual_content", "language", "gambling",
                "substance_references", "user_interaction", "user_generated_content", "purchases",
            )
        },
        "app_access": {
            "contains_ads": "no",
            "login_required": "no",
            "account_creation": "no",
            "account_deletion": "not_applicable",
            "sensitive_permissions": "no",
            "financial_features": "no",
            "health_features": "no",
            "government_affiliation": "no",
            "external_review_access": "not_applicable",
            "other_requirements": "not_applicable",
        },
    }
    for kind, payload in answers.items():
        response = env.client.put(f"{base}/questionnaires/{kind}", headers=env.headers, json={"answers": payload})
        assert response.status_code == 200, response.text
    for key, value in (
        ("data_practices", "No personal data is collected, shared or retained."),
        ("developer_name", "Fixture Studio"),
        ("privacy_contact", "privacy@fixture.example"),
    ):
        response = env.client.post(
            f"{base}/confirmations/{key}",
            headers=env.headers,
            json={"value": value, "evidence": "Confirmed by the developer in the test fixture."},
        )
        assert response.status_code == 200, response.text
    policy = env.client.post(f"{base}/privacy-policy", headers=env.headers)
    assert policy.status_code == 200, policy.text
    _stub_policy_host(monkeypatch, policy.json()["markdown"])
    checked = env.client.post(
        f"{base}/privacy-policy/check-url",
        headers=env.headers,
        params={"url": "https://policy.fixture.example/privacy"},
    )
    assert checked.status_code == 200 and checked.json()["accessible"] is True, checked.text
    hosting = env.client.post(
        f"{base}/confirmations/privacy_policy_hosting_reviewed",
        headers=env.headers,
        json={"value": True, "evidence": "Developer reviewed global accessibility and non-editability."},
    )
    assert hosting.status_code == 200, hosting.text
    approved = env.client.post(f"{base}/approve", headers=env.headers)
    assert approved.status_code == 200, approved.text
    return approved.json()


def _stub_policy_host(monkeypatch, markdown: str) -> None:
    """Replace only the outbound HTTPS fetch; every compliance rule still runs unchanged."""
    from backend import compliance

    body = markdown.encode("utf-8")

    class FakeResponse:
        status = 200

        def getheader(self, name, default=None):
            headers = {"Content-Type": "text/plain; charset=utf-8", "Content-Length": str(len(body))}
            return headers.get(name, default)

        def read(self, _limit):
            return body

    class FakeConnection:
        def __init__(self, *_args, **_kwargs):
            pass

        def request(self, *_args, **_kwargs):
            return None

        def getresponse(self):
            return FakeResponse()

        def close(self):
            return None

    monkeypatch.setattr(compliance, "_public_https_url", lambda url: ("policy.fixture.example", []))
    monkeypatch.setattr(compliance.http.client, "HTTPSConnection", FakeConnection)
