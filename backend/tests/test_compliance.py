from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import SecretStr

from backend.compliance import (
    ComplianceSuggestion,
    ComplianceSuggestions,
    _contains_credential,
    _public_https_url,
)
from backend.main import create_app
from backend.settings import settings


@pytest.fixture
def client(tmp_path):
    app = create_app(
        database_url=f"sqlite:///{(tmp_path / 'compliance.db').as_posix()}",
        auth_username="developer",
        auth_password="test-only-password",
        auth_secret="test-only-compliance-secret-long-enough-0001",
        start_analysis_worker=False,
    )
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def headers(client):
    login = client.post("/api/v1/auth/login", json={"username": "developer", "password": "test-only-password"})
    return {"Authorization": f"Bearer {login.json()['access_token']}"}


def _app(client, headers, name="Animal Sound Safari"):
    response = client.post("/api/v1/applications", headers=headers, json={
        "name": name, "repository_url": "https://github.com/example/animal-safari",
    })
    assert response.status_code == 201
    return response.json()


def test_compliance_draft_keeps_unknown_data_and_owner_confirms_audience(client, headers):
    app = _app(client, headers)
    base = f"/api/v1/applications/{app['id']}/compliance"
    created = client.post(base, headers=headers, json={})
    assert created.status_code == 201, created.text
    report = created.json()
    assert report["readiness"] == "requires_evidence"
    assert any(row["category"] == "data_collection" and row["value"] == "unknown" for row in report["evidence"])
    assert "No data collected" not in str(report)
    assert report["questionnaires"]["target_audience"]["owner_confirmed"] is False
    assert report["policy_sources"]

    rejected = client.put(base + f"/{report['id']}/questionnaires/target_audience", headers=headers, json={
        "answers": {"owner_confirmed": True, "intended_age_groups": []},
    })
    assert rejected.status_code == 422
    audience = client.put(base + f"/{report['id']}/questionnaires/target_audience", headers=headers, json={
        "answers": {"owner_confirmed": True, "animal_sound_safari_reviewed": True, "intended_age_groups": ["13_15"],
                    "child_directed": False, "mixed_audience": False},
    })
    assert audience.status_code == 200
    assert audience.json()["questionnaires"]["target_audience"]["intended_age_groups"] == ["13_15"]
    assert audience.json()["questionnaires"]["target_audience"]["mixed_audience"] is False


def test_privacy_policy_has_unknown_placeholders_and_exports_formats(client, headers):
    app = _app(client, headers)
    base = f"/api/v1/applications/{app['id']}/compliance"
    report = client.post(base, headers=headers, json={}).json()
    generated = client.post(base + f"/{report['id']}/privacy-policy", headers=headers)
    assert generated.status_code == 200
    assert "[Developer identity required]" in generated.json()["markdown"]
    assert "[Unknown" in generated.json()["markdown"]
    for key, value in (("developer_name", "Example Studio"), ("privacy_contact", "privacy@example.test")):
        saved = client.post(base + f"/{report['id']}/confirmations/{key}", headers=headers,
            json={"value": value, "evidence": "Reviewed and confirmed by the application owner."})
        assert saved.status_code == 200
    revised = client.post(base + f"/{report['id']}/privacy-policy", headers=headers)
    assert revised.status_code == 200
    assert "Example Studio" in revised.json()["markdown"]
    assert "privacy@example.test" in revised.json()["markdown"]
    for fmt, media in (("json", "application/json"), ("markdown", "text/markdown"), ("text", "text/plain"), ("html", "text/html")):
        exported = client.get(base + f"/{report['id']}/export?format={fmt}", headers=headers)
        assert exported.status_code == 200
        assert media in exported.headers["content-type"]


def test_compliance_records_are_application_scoped_and_secrets_rejected(client, headers):
    first = _app(client, headers)
    second = _app(client, headers, "Different app")
    base = f"/api/v1/applications/{first['id']}/compliance"
    report = client.post(base, headers=headers, json={}).json()
    other = client.get(f"/api/v1/applications/{second['id']}/compliance/{report['id']}", headers=headers)
    assert other.status_code == 404
    secret = client.post(base + f"/{report['id']}/confirmations/reviewer_access", headers=headers, json={
        "value": {"password": "do-not-store"}, "evidence": "Owner supplied login credentials",
    })
    assert secret.status_code == 422
    assert _contains_credential({"reviewer_instructions": {"password": "x"}})


def test_compliance_report_and_questionnaires_persist_across_restart(tmp_path):
    database = f"sqlite:///{(tmp_path / 'compliance-restart.db').as_posix()}"
    config = {"database_url": database, "auth_username": "developer", "auth_password": "test-only-password",
              "auth_secret": "test-only-compliance-secret-long-enough-0001", "start_analysis_worker": False}
    with TestClient(create_app(**config)) as first:
        login = first.post("/api/v1/auth/login", json={"username": "developer", "password": "test-only-password"}).json()
        headers = {"Authorization": f"Bearer {login['access_token']}"}
        app = _app(first, headers)
        path = f"/api/v1/applications/{app['id']}/compliance"
        report = first.post(path, headers=headers, json={}).json()
        first.put(path + f"/{report['id']}/questionnaires/content_rating", headers=headers, json={
            "answers": {"violence": "no", "fear_or_horror": "review"},
        })
    with TestClient(create_app(**config)) as second:
        login = second.post("/api/v1/auth/login", json={"username": "developer", "password": "test-only-password"}).json()
        headers = {"Authorization": f"Bearer {login['access_token']}"}
        rows = second.get(f"/api/v1/applications/{app['id']}/compliance", headers=headers).json()
        assert rows[0]["id"] == report["id"]
        assert rows[0]["questionnaires"]["content_rating"]["violence"] == "no"
        assert rows[0]["questionnaires"]["content_rating"]["fear_or_horror"] == "review"


def test_url_checker_rejects_loopback_private_and_non_https_targets():
    for target in ("http://example.com/privacy", "https://127.0.0.1/", "https://localhost/", "https://[::1]/"):
        with pytest.raises(HTTPException) as error:
            _public_https_url(target)
        assert error.value.status_code == 422


def test_mock_ai_recommendations_are_persisted_as_unverified_and_idempotent(client, headers, monkeypatch):
    monkeypatch.setattr(settings, "ai_mode", "mock")
    app = _app(client, headers)
    base = f"/api/v1/applications/{app['id']}/compliance"
    report = client.post(base, headers=headers, json={}).json()
    confirmed = client.post(base + f"/{report['id']}/confirmations/data_practices", headers=headers, json={
        "value": "Review collection behavior and SDK privacy details directly.",
        "evidence": "Owner reviewed the local implementation and provider disclosures.",
    })
    assert confirmed.status_code == 200
    result = client.post(base + f"/{report['id']}/ai-recommendations", headers={**headers, "Idempotency-Key": "compliance-draft-001"})
    assert result.status_code == 200
    suggestion = result.json()["suggestions"][0]
    assert suggestion["verification_status"] == "inferred"
    assert suggestion["requires_human_review"] is True
    replay = client.post(base + f"/{report['id']}/ai-recommendations", headers={**headers, "Idempotency-Key": "compliance-draft-001"})
    assert replay.json()["replayed"] is True


def test_openai_uses_only_confirmed_facts_and_drops_unsupported_fact_citations(client, headers, monkeypatch):
    import openai

    monkeypatch.setattr(settings, "ai_mode", "openai")
    monkeypatch.setattr(settings, "openai_api_key", SecretStr("test-openai-secret-that-is-never-returned"))
    seen = {}

    class FakeOpenAI:
        def __init__(self, **kwargs):
            self.responses = SimpleNamespace(parse=self.parse)

        def parse(self, **kwargs):
            seen.update(kwargs)
            return SimpleNamespace(status="completed", output_parsed=ComplianceSuggestions(suggestions=[
                ComplianceSuggestion(field="privacy_policy", suggested_text="Unsupported claim", supporting_fact_keys=["not_confirmed"]),
                ComplianceSuggestion(field="data_safety", suggested_text="Review confirmed facts.", supporting_fact_keys=["data_practices"]),
            ]), usage=SimpleNamespace(input_tokens=100, output_tokens=100))

    monkeypatch.setattr(openai, "OpenAI", FakeOpenAI)
    app = _app(client, headers)
    base = f"/api/v1/applications/{app['id']}/compliance"
    report = client.post(base, headers=headers, json={}).json()
    client.post(base + f"/{report['id']}/confirmations/data_practices", headers=headers, json={
        "value": "Analytics data is processed for usage statistics.",
        "evidence": "Confirmed in provider configuration and privacy notice review.",
    })
    response = client.post(base + f"/{report['id']}/ai-recommendations", headers=headers)
    assert response.status_code == 200, response.text
    user_message = seen["input"][1]["content"]
    assert "data_practices" in user_message
    assert "not_confirmed" not in user_message
    suggestions = response.json()["suggestions"]
    assert len(suggestions) == 1
    assert suggestions[0]["verification_status"] == "inferred"
    assert suggestions[0]["supporting_fact_keys"] == ["data_practices"]

