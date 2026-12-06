"""Phase 11: signing profiles can only resolve administrator-bound, namespaced secrets."""

import json

import pytest
from fastapi.testclient import TestClient

from backend.builds.engine import BuildEngineError
from backend.builds.signing import signing_environment
from backend.main import create_app
from backend.security.signing_secrets import SecretScope, status
from backend.settings import settings

STORE, KEY = "PLAYPUBLISH_SIGNING_GAME_STORE", "PLAYPUBLISH_SIGNING_GAME_KEY"
TOOL_VARIABLES = {
    "PATH",
    "SYSTEMROOT",
    "WINDIR",
    "TEMP",
    "TMP",
    "JAVA_HOME",
    "ANDROID_HOME",
    "ANDROID_SDK_ROOT",
}


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "signing_profile_dir", str(tmp_path / "signing"))
    for name, value in {
        STORE: "store-secret-value",
        KEY: "key-secret-value",
        "OPENAI_API_KEY": "sk-should-never-resolve",
        "GITHUB_TOKEN": "ghp_should_never_resolve",
        "APP_AUTH_SECRET": "auth-secret-should-never-resolve",
    }.items():
        monkeypatch.setenv(name, value)
    app = create_app(
        database_url=f"sqlite:///{(tmp_path / 'signing.db').as_posix()}",
        auth_username="developer",
        auth_password="test-only-password",
        auth_secret="test-only-secret-that-is-long-enough-0001",
        start_analysis_worker=False,
    )
    with TestClient(app) as client:
        token = client.post(
            "/api/v1/auth/token", json={"username": "developer", "password": "test-only-password"}
        ).json()["access_token"]
        headers = {"Authorization": f"Bearer {token}"}
        ids = []
        for name in ("Game A", "Game B"):
            ids.append(
                client.post(
                    "/api/v1/applications",
                    headers=headers,
                    json={"name": name, "repository_url": f"https://github.com/example/{name[-1]}"},
                ).json()["id"]
            )
        monkeypatch.setattr(
            settings, "signing_secret_bindings", json.dumps({STORE: [ids[0]], KEY: [ids[0]]})
        )
        yield client, headers, ids


def create_profile(client, headers, app_id, store=STORE, key=KEY):
    return client.post(
        f"/api/v1/applications/{app_id}/signing-profiles",
        headers=headers,
        json={
            "name": "upload",
            "key_alias": "upload",
            "store_password_env": store,
            "key_password_env": key,
            "test_only": True,
        },
    )


@pytest.mark.parametrize(
    "reference", ["OPENAI_API_KEY", "GITHUB_TOKEN", "APP_AUTH_SECRET", "DATABASE_URL", "PATH"]
)
def test_arbitrary_backend_variables_are_rejected(env, reference):
    client, headers, ids = env
    response = create_profile(client, headers, ids[0], store=reference)
    assert response.status_code == 422
    assert "sk-should" not in response.text and "ghp_" not in response.text


def test_namespaced_secret_must_be_bound_to_the_application(env):
    client, headers, ids = env
    assert create_profile(client, headers, ids[0]).status_code == 201
    other = create_profile(client, headers, ids[1])
    assert other.status_code == 422
    assert "SIGNING_SECRET_BINDINGS" in other.json()["detail"]


def test_missing_namespaced_secret_is_refused(env, monkeypatch):
    client, headers, ids = env
    monkeypatch.delenv(STORE)
    response = create_profile(client, headers, ids[0])
    assert response.status_code == 422
    assert "configured on the backend" in response.json()["detail"]


def test_credential_status_reports_availability_without_values(env, monkeypatch):
    client, headers, ids = env
    created = create_profile(client, headers, ids[0]).json()
    url = f"/api/v1/applications/{ids[0]}/signing-profiles/{created['id']}/credential-status"
    ready = client.get(url, headers=headers)
    assert ready.json()["ready"] is True and ready.json()["keystore_present"] is False
    monkeypatch.delenv(KEY)
    missing = client.get(url, headers=headers).json()
    assert missing["key_password"] == "unavailable" and missing["ready"] is False
    for secret in ("store-secret-value", "key-secret-value", STORE, KEY):
        assert secret not in json.dumps(missing)
    foreign = f"/api/v1/applications/{ids[1]}/signing-profiles/{created['id']}/credential-status"
    assert client.get(foreign, headers=headers).status_code == 404


def test_subprocess_environment_is_minimal(monkeypatch):
    monkeypatch.setenv(STORE, "s")
    monkeypatch.setenv(KEY, "k")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-x")
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pw@db/x")
    monkeypatch.setattr(settings, "signing_secret_bindings", json.dumps({STORE: ["a"], KEY: ["a"]}))
    env = signing_environment(STORE, KEY, SecretScope("a"))
    assert set(env) <= TOOL_VARIABLES | {STORE, KEY}
    with pytest.raises(BuildEngineError):
        signing_environment("OPENAI_API_KEY", KEY, SecretScope("a"))


def test_wildcard_binding_is_ignored_in_production(monkeypatch):
    monkeypatch.setenv(STORE, "s")
    monkeypatch.setattr(settings, "signing_secret_bindings", json.dumps({STORE: ["*"]}))
    assert status(STORE, SecretScope("any")) == "available"
    monkeypatch.setattr(settings, "app_env", "production")
    assert status(STORE, SecretScope("any")) == "not_bound"
    monkeypatch.setattr(
        settings, "signing_secret_bindings", json.dumps({STORE: ["com.example.bound"]})
    )
    assert status(STORE, SecretScope("any", "com.example.bound")) == "available"
    assert status(STORE, SecretScope("any", "com.example.other")) == "not_bound"
