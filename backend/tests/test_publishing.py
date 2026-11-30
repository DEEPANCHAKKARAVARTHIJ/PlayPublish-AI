import pytest
from fastapi.testclient import TestClient

from backend.database.models import Application
from backend.google_play import (
    ANDROID_PUBLISHER_SCOPE,
    GooglePlayApiClient,
    GooglePlayError,
    MockGooglePlayClient,
    make_publisher,
)
from backend.main import create_app
from backend.settings import settings


@pytest.fixture
def publishing_client(tmp_path):
    app = create_app(database_url=f"sqlite:///{(tmp_path / 'publishing.db').as_posix()}",
                     auth_username="developer", auth_password="test-only-password",
                     auth_secret="test-only-publishing-secret-long-enough-001", start_analysis_worker=False)
    with TestClient(app) as client:
        login = client.post("/api/v1/auth/login", json={"username": "developer", "password": "test-only-password"})
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        created = client.post("/api/v1/applications", headers=headers,
                              json={"name": "Test Game", "repository_url": "https://github.com/example/game"})
        assert created.status_code == 201
        application = created.json()
        with app.state.session_factory() as db:
            row = db.get(Application, application["id"])
            row.package_name = "com.example.game"
            db.commit()
        yield client, headers, application["id"]


def test_mock_connection_is_explicitly_simulated_without_external_calls(publishing_client, monkeypatch):
    client, headers, application_id = publishing_client
    monkeypatch.setattr(settings, "google_play_mode", "mock")
    path = f"/api/v1/applications/{application_id}/google-play/connection"
    configured = client.put(path, headers=headers, json={"package_name": "com.example.game", "mode": "mock"})
    assert configured.status_code == 200, configured.text
    assert "token" not in configured.text.casefold()
    result = client.post(path + "/test", headers=headers, json={})
    assert result.status_code == 200, result.text
    assert result.json()["simulated"] is True
    assert result.json()["external_request_made"] is False


def test_dry_run_configuration_is_available_without_enabling_live_credentials(publishing_client, monkeypatch):
    client, headers, application_id = publishing_client
    monkeypatch.setattr(settings, "google_play_mode", "mock")
    path = f"/api/v1/applications/{application_id}/google-play/connection"
    configured = client.put(path, headers=headers, json={"package_name": "com.example.game", "mode": "dry_run"})
    assert configured.status_code == 200, configured.text
    result = client.post(path + "/test", headers=headers, json={})
    assert result.status_code == 200
    assert result.json()["external_request_made"] is False
    assert result.json()["status"] == "prepared_locally"


def test_live_connection_requires_backend_mode_and_never_returns_credential_path(publishing_client, monkeypatch):
    client, headers, application_id = publishing_client
    monkeypatch.setattr(settings, "google_play_mode", "mock")
    monkeypatch.setattr(settings, "google_play_credentials_file", "C:/private/google-service-account.json")
    path = f"/api/v1/applications/{application_id}/google-play/connection"
    response = client.put(path, headers=headers, json={"package_name": "com.example.game", "mode": "live",
                                                        "credential_reference": "service_account_file_env"})
    assert response.status_code == 409
    assert "private" not in response.text


def test_connection_package_must_match_analysis_bound_application(publishing_client):
    client, headers, application_id = publishing_client
    path = f"/api/v1/applications/{application_id}/google-play/connection"
    response = client.put(path, headers=headers, json={"package_name": "com.other.game", "mode": "mock"})
    assert response.status_code == 409


class _FakeRequest:
    def __init__(self, service, path, params):
        self.service, self.path, self.params = service, path, params

    def execute(self, num_retries=0):
        self.service.calls.append((self.path, self.params, num_retries))
        return self.service.responses.get(self.path, {})


class _FakeResource:
    def __init__(self, service, path=""):
        self.service, self.path = service, path

    def __getattr__(self, name):
        path = f"{self.path}.{name}" if self.path else name
        if name in {"edits", "tracks", "listings", "bundles", "images"}:
            return lambda: _FakeResource(self.service, path)
        return lambda **kwargs: _FakeRequest(self.service, path, kwargs)


class _FakeService(_FakeResource):
    def __init__(self, responses=None):
        self.calls = []
        self.responses = responses or {}
        super().__init__(self)


def test_google_publisher_uses_official_api_surface_through_fake_transport():
    transport = _FakeService({
        "edits.insert": {"id": "edit-1"},
        "edits.tracks.list": {"tracks": [{"track": "internal"}]},
        "edits.commit": {"id": "edit-1"},
    })
    client = GooglePlayApiClient("com.example.game")
    client._service = transport
    assert client.create_edit()["id"] == "edit-1"
    assert client.tracks("edit-1") == [{"track": "internal"}]
    client.commit_edit("edit-1", changes_not_sent_for_review=True)
    assert [call[0] for call in transport.calls] == ["edits.insert", "edits.tracks.list", "edits.commit"]
    assert all(call[2] == 0 for call in transport.calls)
    assert transport.calls[-1][1]["changesNotSentForReview"] is True


def test_google_publisher_errors_are_sanitized_and_uncertain_commits_are_flagged():
    class ForbiddenRequest:
        def execute(self, **_kwargs):
            error = RuntimeError("token=service-secret")
            error.resp = type("Response", (), {"status": 403})()
            raise error

    client = GooglePlayApiClient("com.example.game")
    with pytest.raises(GooglePlayError) as denied:
        client._execute("track discovery", ForbiddenRequest())
    assert denied.value.code == "permission_denied"
    assert "service-secret" not in str(denied.value)

    class UnknownRequest:
        def execute(self, **_kwargs):
            raise TimeoutError("private response body")

    with pytest.raises(GooglePlayError) as unknown:
        client._execute("edit commit", UnknownRequest())
    assert unknown.value.outcome_unknown is True
    assert "private response body" not in str(unknown.value)


def test_live_client_uses_google_application_default_credentials_without_network(monkeypatch):
    import google.auth
    import google_auth_httplib2
    import googleapiclient.discovery
    import httplib2

    from backend.settings import settings

    observed = {}
    monkeypatch.setattr(settings, "google_play_credentials_file", None)
    monkeypatch.setattr(google.auth, "default", lambda *, scopes: ("fake-credentials", "fake-project"))
    monkeypatch.setattr(httplib2, "Http", lambda *, timeout: ("http", timeout))
    monkeypatch.setattr(google_auth_httplib2, "AuthorizedHttp", lambda credentials, *, http: (credentials, http))

    def fake_build(api, version, *, http, cache_discovery):
        observed.update(api=api, version=version, http=http, cache_discovery=cache_discovery)
        return _FakeService()

    monkeypatch.setattr(googleapiclient.discovery, "build", fake_build)
    client = GooglePlayApiClient("com.example.game")
    client._api()
    assert observed["api"] == "androidpublisher"
    assert observed["version"] == "v3"
    assert observed["cache_discovery"] is False
    assert observed["http"][0] == "fake-credentials"
    assert observed["http"][1] == ("http", settings.google_play_request_timeout_seconds)
    # The mock factory never constructs credentials or a Google API service.
    assert isinstance(make_publisher("mock", "com.example.game"), MockGooglePlayClient)
    assert ANDROID_PUBLISHER_SCOPE == "https://www.googleapis.com/auth/androidpublisher"


def test_google_credential_load_failures_do_not_disclose_backend_paths(monkeypatch):
    from backend.settings import settings

    protected_path = "C:/very-private/path/service-account.json"
    monkeypatch.setattr(settings, "google_play_credentials_file", protected_path)
    with pytest.raises(GooglePlayError) as error:
        GooglePlayApiClient("com.example.game")._api()
    assert error.value.code == "authentication"
    assert protected_path not in str(error.value)
