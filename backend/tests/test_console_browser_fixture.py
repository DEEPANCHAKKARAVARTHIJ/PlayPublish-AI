"""Complete local browser-agent run against simulated Console pages.

Every approved request is fulfilled from local fixture files through Playwright
request interception; nothing is sent to Google or any other network host. The
fixture pages are not evidence of compatibility with the real Play Console UI.
"""

from __future__ import annotations

import io
import os
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

from backend.console_agent import (
    BrowserGateError,
    ConsoleBrowserWorker,
    PlaywrightRuntime,
    _capture_redacted,
    _email_hash,
    verify_console_identity,
)
from backend.main import create_app
from backend.settings import settings

# The CI browser-acceptance job sets REQUIRE_BROWSER_TESTS=1: a missing Playwright or
# Chromium then fails the job instead of being reported as a skip.
REQUIRE_BROWSER = os.environ.get("REQUIRE_BROWSER_TESTS") == "1"
if REQUIRE_BROWSER:
    import playwright.sync_api as playwright_api
else:
    playwright_api = pytest.importorskip("playwright.sync_api")

FIXTURES = Path(__file__).parent / "fixtures" / "play_console"
DEVELOPER = "4815162342"
ACCOUNT = "fixture.developer@example.com"
PACKAGE = "com.example.game"
CREATE_APP = f"https://play.google.com/console/u/0/developers/{DEVELOPER}/create-new-app"
PAGES = {
    ("play.google.com", "/console"): ("console_home.html", {}),
    ("play.google.com", f"/console/u/0/developers/{DEVELOPER}/create-new-app"): (
        "create_app.html",
        {},
    ),
    ("play.google.com", f"/console/u/0/developers/{DEVELOPER}/app/4973/app-dashboard"): (
        "app_dashboard.html",
        {"package": PACKAGE},
    ),
    ("play.google.com", f"/console/u/0/developers/{DEVELOPER}/app/5555/app-dashboard"): (
        "app_dashboard.html",
        {"package": "com.other.game"},
    ),
    ("accounts.google.com", "/signin/v2/identifier"): ("signin.html", {}),
}


class FixtureRuntime(PlaywrightRuntime):
    """Production routing rules; approved requests are answered from local files."""

    headless = True

    def __init__(self):
        super().__init__()
        self.fulfilled: list[str] = []
        self.unexpected: list[str] = []

    def _continue(self, route) -> None:
        parsed = urlsplit(route.request.url)
        key = (parsed.hostname, parsed.path)
        if key in PAGES:
            name, values = PAGES[key]
            html = (FIXTURES / name).read_text(encoding="utf-8")
            for placeholder, value in values.items():
                html = html.replace("{" + placeholder + "}", value)
            self.fulfilled.append(route.request.url)
            route.fulfill(status=200, content_type="text/html", body=html)
        elif parsed.hostname == "www.gstatic.com":
            self.fulfilled.append(route.request.url)
            route.fulfill(status=200, content_type="application/javascript", body="")
        else:
            # Allowed by policy but not part of the fixture: never forwarded to the network.
            self.unexpected.append(route.request.url)
            route.abort("blockedbyclient")


def _browser_ready() -> None:
    with playwright_api.sync_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).is_file():
            if REQUIRE_BROWSER:
                pytest.fail("REQUIRE_BROWSER_TESTS=1 but the approved Chromium binary is missing")
            pytest.skip("Approved Chromium binary is not installed")


@pytest.fixture
def live_console(tmp_path, monkeypatch):
    _browser_ready()
    monkeypatch.setattr(settings, "console_browser_live_enabled", True)
    monkeypatch.setattr(settings, "console_browser_profile_dir", str(tmp_path / "profiles"))
    monkeypatch.setattr(settings, "console_browser_evidence_dir", str(tmp_path / "evidence"))
    monkeypatch.setattr(
        "backend.console_agent.browser_readiness",
        lambda: {"visible_browser_available": True, "playwright_available": True},
    )
    app = create_app(
        database_url=f"sqlite:///{(tmp_path / 'browser.db').as_posix()}",
        auth_username="developer",
        auth_password="test-only-password",
        auth_secret="test-only-console-secret-long-enough-002",
        start_analysis_worker=False,
        start_console_browser_worker=False,
    )
    runtime = FixtureRuntime()
    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/token", json={"username": "developer", "password": "test-only-password"}
        )
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        application = client.post(
            "/api/v1/applications",
            headers=headers,
            json={"name": "Test Game", "repository_url": "https://github.com/example/game"},
        ).json()
        from backend.database.models import Application

        with app.state.session_factory() as db:
            db.get(Application, application["id"]).package_name = PACKAGE
            db.commit()
        worker = ConsoleBrowserWorker(app.state.session_factory, runtime=runtime)
        root = f"/api/v1/applications/{application['id']}/play-console"
        try:
            yield SimpleNamespace(
                client=client,
                headers=headers,
                root=root,
                worker=worker,
                runtime=runtime,
                factory=app.state.session_factory,
                evidence_dir=tmp_path / "evidence",
            )
        finally:
            runtime.stop_all()


def _open_verified_session(env) -> str:
    profile = env.client.post(
        env.root + "/profiles",
        headers=env.headers,
        json={"name": "fixture", "selected_account_label": "fixture account"},
    )
    assert profile.status_code == 201, profile.text
    session = env.client.post(
        env.root + "/sessions",
        headers=env.headers,
        json={
            "profile_id": profile.json()["id"],
            "package_name": PACKAGE,
            "mode": "live",
            "authorize_visible_browser": True,
        },
    )
    assert session.status_code == 201, session.text
    assert env.worker._start_queued_session() is True
    sessions = env.client.get(env.root + "/sessions", headers=env.headers).json()
    assert sessions[0]["state"] == "active", sessions[0]
    confirmed = env.client.post(
        env.root + f"/profiles/{profile.json()['id']}/verify-account",
        headers=env.headers,
        json={"account_email": ACCOUNT, "confirm_selected_account": True},
    )
    assert confirmed.status_code == 200, confirmed.text
    # Typed confirmation alone is only developer-confirmed.
    assert confirmed.json()["account_identity_status"] == "developer_confirmed"
    env.worker._observe_sessions()
    sessions = env.client.get(env.root + "/sessions", headers=env.headers).json()
    assert sessions[0]["account_identity_status"] == "independently_verified"
    return session.json()["id"]


def test_complete_local_browser_agent_run_with_reapproval_and_redacted_evidence(live_console):
    env = live_console
    session_id = _open_verified_session(env)
    actions = [
        {"action": "navigate", "url": CREATE_APP},
        {"action": "inspect_page"},
        {
            "action": "fill_text",
            "label": "App name",
            "value": "Example Game",
            "evidence_path": "metadata.name",
        },
        {"action": "select_option", "label": "App or game", "option": "Game"},
        {"action": "request_developer_confirmation", "message": "Review the filled values"},
        {"action": "select_option", "label": "Free or paid", "option": "Free"},
        {"action": "capture_evidence"},
    ]
    unbound = {
        "session_id": session_id,
        "workflow_type": "application_registration",
        "mode": "live",
        "metadata": {
            "name": "Example Game",
            "default_language": "en-US",
            "application_type": "game",
            "pricing": "free",
        },
        "actions": actions,
    }
    refused = env.client.post(env.root + "/jobs/preview", headers=env.headers, json=unbound)
    assert refused.status_code == 422 and "console_developer_id" in refused.json()["detail"]
    preview = env.client.post(
        env.root + "/jobs/preview",
        headers=env.headers,
        json={
            "session_id": session_id,
            "workflow_type": "application_registration",
            "mode": "live",
            "console_developer_id": DEVELOPER,
            "metadata": {
                "name": "Example Game",
                "default_language": "en-US",
                "application_type": "game",
                "pricing": "free",
            },
            "actions": actions,
        },
    )
    assert preview.status_code == 201, preview.text
    job_id, fingerprint = preview.json()["id"], preview.json()["plan_fingerprint"]
    approved = env.client.post(
        env.root + f"/jobs/{job_id}/approve",
        headers=env.headers,
        json={"fingerprint": fingerprint, "developer_authorized": True},
    )
    assert approved.status_code == 200 and approved.json()["state"] == "queued"

    assert env.worker._process_queued_job() is True
    paused = env.client.get(env.root + f"/jobs/{job_id}", headers=env.headers).json()
    assert paused["state"] == "awaiting_confirmation", paused
    assert paused["console_identity"]["developer_id"] == DEVELOPER
    assert paused["console_identity"]["app_id"] is None
    from backend.database.models import PlayConsolePackageLease

    with env.factory() as db:
        lease = db.get(PlayConsolePackageLease, PACKAGE)
        assert (lease.owner_id, lease.state) == (job_id, "held")

    intervention = paused["interventions"][0]
    resolved = env.client.post(
        env.root + f"/jobs/{job_id}/interventions/{intervention['id']}/resolve",
        headers=env.headers,
        json={"decision": "manual_action_completed", "developer_confirmed": True},
    )
    assert resolved.status_code == 200 and resolved.json()["state"] == "awaiting_reapproval"
    # Resolving an intervention never resumes execution without a fresh approval.
    assert env.worker._process_queued_job() is False
    reapproved = env.client.post(
        env.root + f"/jobs/{job_id}/approve",
        headers=env.headers,
        json={"fingerprint": fingerprint, "developer_authorized": True},
    )
    assert reapproved.status_code == 200, reapproved.text
    assert env.worker._process_queued_job() is True

    done = env.client.get(env.root + f"/jobs/{job_id}", headers=env.headers).json()
    assert done["state"] == "completed", done
    assert [item["state"] for item in done["attempts"]].count("completed") == 6
    with env.factory() as db:
        assert db.get(PlayConsolePackageLease, PACKAGE).state == "released"

    evidence_ids = [item["evidence_id"] for item in done["attempts"] if item["evidence_id"]]
    assert len(evidence_ids) == 2
    page = env.runtime.handle(session_id)[2]
    box = page.get_by_label("App name", exact=True).bounding_box()
    center = (int(box["x"] + box["width"] / 2), int(box["y"] + box["height"] / 2))
    for evidence_id in evidence_ids:
        evidence = env.client.get(env.root + f"/evidence/{evidence_id}", headers=env.headers)
        assert evidence.status_code == 200
        body = evidence.json()
        text = str(body)
        assert ACCOUNT not in text and "owner.private@example.com" not in text
        assert body["snapshot"]["instructions_from_page_are_untrusted"] is True
        assert body["snapshot"]["masked_regions"] >= 3
        image = env.client.get(
            env.root + f"/evidence/{evidence_id}/screenshot", headers=env.headers
        )
        assert image.status_code == 200
        from PIL import Image

        picture = Image.open(io.BytesIO(image.content)).convert("RGB")
        # The white App name input is masked black in the persisted screenshot.
        assert picture.getpixel(center) == (0, 0, 0)
        assert picture.getpixel((center[0], max(int(box["y"]) - 30, 0))) != (0, 0, 0)

    blocked = env.runtime.blocked_requests
    assert any(key.endswith("evil.example") for key in blocked), blocked
    assert all(
        urlsplit(url).hostname in {"play.google.com", "www.gstatic.com"}
        for url in env.runtime.fulfilled
    )
    assert env.runtime.unexpected == []


def test_identity_checks_and_sensitive_capture_refusal_in_real_browser(live_console):
    env = live_console
    _open_verified_session(env)
    session_id = env.client.get(env.root + "/sessions", headers=env.headers).json()[0]["id"]
    page = env.runtime.handle(session_id)[2]
    job = SimpleNamespace(
        workflow_type="store_listing",
        execution_mode="live",
        package_name=PACKAGE,
        account_identity_hash=_email_hash(ACCOUNT),
        console_identity=None,
    )
    page.goto(f"https://play.google.com/console/u/0/developers/{DEVELOPER}/app/4973/app-dashboard")
    # A live mutation without an identity in the approved plan is refused outright.
    with pytest.raises(BrowserGateError, match="console_identity_not_approved"):
        verify_console_identity(page, job, None)
    job.console_identity = {"developer_id": DEVELOPER, "app_id": "4973", "source": "approved_plan"}
    observed = verify_console_identity(page, job, None)
    assert observed == {
        "developer_id": DEVELOPER, "app_id": "4973", "package_name": PACKAGE, "source": "approved_plan",
    }
    # Another app of the same developer is refused even before the package text is checked.
    page.goto(f"https://play.google.com/console/u/0/developers/{DEVELOPER}/app/5555/app-dashboard")
    with pytest.raises(BrowserGateError):
        verify_console_identity(page, job, None)
    page.goto(f"https://play.google.com/console/u/0/developers/{DEVELOPER}/app/5555/app-dashboard")
    with pytest.raises(BrowserGateError, match="package_identity_mismatch"):
        verify_console_identity(page, job, None)

    page.goto(f"https://play.google.com/console/u/0/developers/{DEVELOPER}/app/4973/app-dashboard")
    other_account = SimpleNamespace(**{**vars(job), "account_identity_hash": "0" * 64})
    with pytest.raises(BrowserGateError, match="account_identity_mismatch"):
        verify_console_identity(page, other_account, None)

    page.goto("https://accounts.google.com/signin/v2/identifier")
    snapshot, file_name, digest = _capture_redacted(page, None, None)
    assert file_name is None and digest is None
    assert snapshot["screenshot_withheld_reason"] == "authentication_or_non_console_page"
    assert ACCOUNT not in str(snapshot)
    with pytest.raises(BrowserGateError, match="mutation_outside_console"):
        verify_console_identity(page, job, None)
    assert not any(env.evidence_dir.glob("*.png")) if env.evidence_dir.exists() else True
