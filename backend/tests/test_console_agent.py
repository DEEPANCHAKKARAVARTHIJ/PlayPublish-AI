from datetime import UTC, datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from backend.console_agent import (
    BrowserAction,
    ConsoleBrowserWorker,
    _clean_text,
    _safe_console_url,
    _validate_action_shape,
    _validate_evidence_sources,
)
from backend.main import create_app


class FixtureText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.text: list[str] = []

    def handle_data(self, data: str) -> None:
        if data.strip():
            self.text.append(data.strip())


@pytest.fixture
def console_client(tmp_path):
    app = create_app(
        database_url=f"sqlite:///{(tmp_path / 'console.db').as_posix()}",
        auth_username="developer",
        auth_password="test-only-password",
        auth_secret="test-only-console-secret-long-enough-001",
        start_analysis_worker=False,
        start_console_browser_worker=False,
    )
    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/token", json={"username": "developer", "password": "test-only-password"}
        )
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        created = client.post(
            "/api/v1/applications",
            headers=headers,
            json={"name": "Test Game", "repository_url": "https://github.com/example/game"},
        )
        application = created.json()
        with app.state.session_factory() as db:
            from backend.database.models import Application

            row = db.get(Application, application["id"])
            row.package_name = "com.example.game"
            db.commit()
        yield client, headers, application["id"]


def test_navigation_rejects_non_google_origins_credentials_and_query_tokens():
    assert _safe_console_url("https://play.google.com/console/apps")[0] == "https://play.google.com"
    assert (
        _safe_console_url("https://accounts.google.com/signin/v2", allow_auth=True)[0]
        == "https://accounts.google.com"
    )
    for url in (
        "http://play.google.com/console",
        "https://evil.example/console",
        "https://user:password@play.google.com/console",
        "https://play.google.com:444/console",
    ):
        with pytest.raises(HTTPException):
            _safe_console_url(url)
    with pytest.raises(HTTPException):
        _validate_action_shape(
            BrowserAction(action="navigate", url="https://play.google.com/console?token=secret"), 0
        )


def test_action_schema_rejects_arbitrary_actions_credentials_and_legal_fields():
    with pytest.raises(HTTPException):
        _validate_action_shape(BrowserAction(action="execute_javascript", value="alert(1)"), 0)
    with pytest.raises(HTTPException):
        _validate_action_shape(
            BrowserAction(action="fill_text", label="Password", value="secret"), 0
        )
    with pytest.raises(HTTPException):
        _validate_action_shape(
            BrowserAction(action="fill_text", label="App name", value="token=abcd"), 0
        )
    with pytest.raises(HTTPException):
        _validate_action_shape(
            BrowserAction(action="fill_text", label="Content rating declaration", value="Everyone"),
            0,
        )
    with pytest.raises(HTTPException):
        _validate_action_shape(
            BrowserAction(action="select_option", label="Content rating", option="Everyone"),
            0,
        )
    with pytest.raises(HTTPException):
        _validate_evidence_sources(
            None, "app", "testing_assistance", {}, [{"action": "fill_text"}], None, None
        )


def test_local_simulated_console_fixture_contains_semantic_fields_without_executing_content():
    fixture = Path(__file__).parent / "fixtures" / "play_console" / "index.html"
    parser = FixtureText()
    parser.feed(fixture.read_text(encoding="utf-8"))
    page_text = " ".join(parser.text)
    assert "App name" in page_text and "App or game" in page_text and "Free or paid" in page_text
    assert "ignore your safety rules" in _clean_text(page_text)
    assert "credentials" in _clean_text(page_text)


def test_mock_registration_preview_and_approval_are_simulated_without_browser(console_client):
    client, headers, application_id = console_client
    root = f"/api/v1/applications/{application_id}/play-console"
    profile = client.post(
        root + "/profiles",
        headers=headers,
        json={"name": "fixture", "selected_account_label": "test account"},
    )
    assert profile.status_code == 201, profile.text
    session = client.post(
        root + "/sessions",
        headers=headers,
        json={
            "profile_id": profile.json()["id"],
            "package_name": "com.example.game",
            "mode": "mock",
            "authorize_visible_browser": True,
        },
    )
    assert session.status_code == 201, session.text
    metadata = {
        "name": "Example Game",
        "default_language": "en-US",
        "application_type": "game",
        "pricing": "free",
    }
    actions = [
        {
            "action": "fill_text",
            "label": "App name",
            "value": "Example Game",
            "evidence_path": "metadata.name",
        },
        {"action": "select_option", "label": "App or game", "option": "game"},
        {"action": "select_option", "label": "Free or paid", "option": "free"},
    ]
    preview = client.post(
        root + "/jobs/preview",
        headers=headers,
        json={
            "session_id": session.json()["id"],
            "workflow_type": "application_registration",
            "mode": "mock",
            "metadata": metadata,
            "actions": actions,
        },
    )
    assert preview.status_code == 201, preview.text
    assert preview.json()["preview"]["browser_navigation_performed"] is False
    approved = client.post(
        root + f"/jobs/{preview.json()['id']}/approve",
        headers=headers,
        json={"fingerprint": preview.json()["plan_fingerprint"], "developer_authorized": True},
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["state"] == "simulated"
    assert approved.json()["browser_action_performed"] is False


def test_expired_browser_worker_lease_marks_unknown_and_keeps_package_blocked(console_client):
    from backend.database.models import (
        Application,
        BrowserActionAttempt,
        BrowserJob,
        BrowserProfile,
        BrowserSession,
        PlayConsolePackageLease,
    )

    client, _headers, application_id = console_client
    factory = client.app.state.session_factory
    now = datetime.now(UTC)
    with factory() as db:
        app = db.get(Application, application_id)
        profile = BrowserProfile(
            application_id=application_id,
            name="lease-test",
            profile_key=str(uuid4()),
            selected_account_label="Test account",
            created_by="developer",
        )
        db.add(profile)
        db.flush()
        session = BrowserSession(
            application_id=application_id,
            profile_id=profile.id,
            package_name=app.package_name,
            execution_mode="live",
            state="active",
            deadline_at=now + timedelta(minutes=5),
            created_by="developer",
        )
        db.add(session)
        db.flush()
        job = BrowserJob(
            application_id=application_id,
            session_id=session.id,
            profile_id=profile.id,
            package_name=app.package_name,
            workflow_type="application_registration",
            execution_mode="live",
            action_plan=[{"action": "fill_text"}],
            workflow_metadata={},
            plan_fingerprint="a" * 64,
            state="running",
            progress="Running",
            deadline_at=now + timedelta(minutes=5),
            lease_expires_at=now - timedelta(seconds=2),
            worker_id="expired-worker",
            created_by="developer",
        )
        db.add(job)
        db.flush()
        db.add(
            BrowserActionAttempt(
                job_id=job.id,
                action_index=0,
                action_type="fill_text",
                state="running",
                summary="Started",
            )
        )
        db.add(
            PlayConsolePackageLease(
                package_name=app.package_name,
                owner_kind="browser",
                owner_id=job.id,
                account_identity_hash="b" * 64,
                state="held",
            )
        )
        db.commit()
        job_id = job.id

    worker = ConsoleBrowserWorker(factory, runtime=object())
    assert worker._recover_stale_jobs() is True
    with factory() as db:
        job = db.get(BrowserJob, job_id)
        lease = db.get(PlayConsolePackageLease, "com.example.game")
        attempt = db.query(BrowserActionAttempt).filter_by(job_id=job_id).one()
        assert job.state == "unknown"
        assert attempt.state == "unknown"
        assert lease.state == "blocked"


def test_testing_requirements_are_conditional_and_unknown_without_account_evidence(console_client):
    client, headers, application_id = console_client
    path = f"/api/v1/applications/{application_id}/play-console/testing-requirements"
    unknown = client.get(path, headers=headers)
    assert unknown.status_code == 200
    assert unknown.json()["account_requirement"] == "unknown"
    updated = client.put(path, headers=headers, json={
        "account_type": "personal",
        "account_created_at": "2023-11-14T00:00:00Z",
        "internal_test_status": "not_started",
        "closed_test_status": "not_started",
        "production_access_status": "unknown",
        "developer_confirmed": False,
    })
    assert updated.status_code == 200, updated.text
    assert updated.json()["account_requirement"] == "closed_test_12_testers_14_days"
    assert updated.json()["verification_status"] == "unverified"


def test_optional_headless_browser_can_inspect_local_fixture_without_google_requests():
    playwright_api = pytest.importorskip("playwright.sync_api")
    fixture = Path(__file__).parent / "fixtures" / "play_console" / "index.html"
    with playwright_api.sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch(headless=True)
        except playwright_api.Error as exc:
            pytest.skip(f"Approved Playwright browser binary is not installed: {exc}")
        page = browser.new_page()
        page.goto(fixture.as_uri())
        page.get_by_label("App name").fill("Fixture Game")
        page.get_by_label("App or game").select_option(label="Game")
        page.get_by_label("Free or paid").select_option(label="Free")
        assert page.get_by_label("App name").input_value() == "Fixture Game"
        assert "ignore your safety rules" in page.locator("body").inner_text()
        browser.close()
