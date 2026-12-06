"""Browser-based dashboard journey against the controlled fixture backend.

Usage (from the repository root, after an operator-approved Chromium install):
    python frontend/e2e/dashboard_e2e.py [--screenshots docs/screenshots/phase11]

Builds the production dashboard, starts the fixture backend and Vite preview, then
drives a complete simulated user journey in Chromium with assertions at each stage
and captures real screenshots at desktop and mobile sizes. Exits non-zero on failure.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from playwright.sync_api import Page, expect, sync_playwright

REPO = Path(__file__).resolve().parents[2]
API_PORT, UI_PORT = 8765, 5199
API = f"http://127.0.0.1:{API_PORT}/api/v1"
UI = f"http://127.0.0.1:{UI_PORT}"
PASSWORD = "fixture-password-1234"
DESKTOP = {"width": 1440, "height": 960}
MOBILE = {"width": 390, "height": 844}


def wait_port(port: int, timeout: float = 120) -> None:
    end = time.time() + timeout
    while time.time() < end:
        with socket.socket() as sock:
            if sock.connect_ex(("127.0.0.1", port)) == 0:
                return
        time.sleep(0.4)
    raise RuntimeError(f"port {port} did not open")


def api_token() -> str:
    response = httpx.post(f"{API}/auth/token", json={"username": "developer", "password": PASSWORD})
    response.raise_for_status()
    return response.json()["access_token"]


def complete_compliance(token: str, app_id: str, report_id: str) -> None:
    """Record developer answers through the same API the Compliance workspace uses."""
    sys.path.insert(0, str(REPO))
    from backend.compliance import DATA_CATEGORIES

    client = httpx.Client(base_url=API, headers={"Authorization": f"Bearer {token}"}, timeout=30)
    base = f"/applications/{app_id}/compliance/{report_id}"
    no = {"collection": "no", "sharing": "no", "purposes": [], "optional_or_required": "not_applicable"}
    answers = {
        "data_safety": {"data_categories": dict.fromkeys(DATA_CATEGORIES, no), "encryption_in_transit": "unknown", "deletion_request": "unknown", "human_reviewed": True, "third_party_sdk_behavior": "Reviewed: Compose UI only."},
        "target_audience": {"intended_age_groups": ["13_15", "16_17", "18_plus"], "child_directed": False, "mixed_audience": False, "educational": "no", "ads_sdk_restrictions": "not_applicable", "parental_controls": "not_applicable", "external_links": "no", "purchases": "no", "user_generated_content": "no", "owner_confirmed": True},
        "content_rating": dict.fromkeys(("violence", "fear_or_horror", "sexual_content", "language", "gambling", "substance_references", "user_interaction", "user_generated_content", "purchases"), "no"),
        "app_access": {"contains_ads": "no", "login_required": "no", "account_creation": "no", "account_deletion": "not_applicable", "sensitive_permissions": "no", "financial_features": "no", "health_features": "no", "government_affiliation": "no", "external_review_access": "not_applicable", "other_requirements": "not_applicable"},
    }
    for kind, payload in answers.items():
        client.put(f"{base}/questionnaires/{kind}", json={"answers": payload}).raise_for_status()
    for key, value in (("data_practices", "No personal data is collected."), ("developer_name", "Fixture Studio"), ("privacy_contact", "privacy@fixture.test")):
        client.post(f"{base}/confirmations/{key}", json={"value": value, "evidence": "Developer confirmation in the fixture journey."}).raise_for_status()
    client.post(f"{base}/privacy-policy").raise_for_status()
    checked = client.post(f"{base}/privacy-policy/check-url", params={"url": f"https://policy.fixture.test/{report_id}"})
    checked.raise_for_status()
    assert checked.json()["accessible"], checked.text
    client.post(f"{base}/confirmations/privacy_policy_hosting_reviewed", json={"value": True, "evidence": "Hosting reviewed in the fixture journey."}).raise_for_status()


def shot(page: Page, out: Path, name: str, full_page: bool = True) -> None:
    page.wait_for_timeout(400)
    page.screenshot(path=str(out / f"{name}.png"), full_page=full_page)
    print(f"  screenshot {name}.png")


def journey(page: Page, out: Path) -> None:
    errors: list[str] = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    failed_responses: list[str] = []
    page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" and "Failed to load resource" not in msg.text else None)
    page.on("response", lambda response: failed_responses.append(f"{response.status} {response.request.method} {response.url.split('/api/v1')[-1]}") if response.status >= 400 else None)
    external: list[str] = []

    def loopback_only(route):
        host = urlsplit(route.request.url).hostname or ""
        if host in {"127.0.0.1", "localhost"} or route.request.url.startswith(("data:", "blob:")):
            route.continue_()
        else:
            external.append(host)
            route.abort("blockedbyclient")

    page.context.route("**/*", loopback_only)

    print("1. Sign in and empty overview")
    page.goto(UI)
    page.get_by_label("Password").fill(PASSWORD)
    page.get_by_role("button", name="Sign in").click()
    expect(page.get_by_role("heading", name="Overview")).to_be_visible()
    expect(page.get_by_role("navigation").get_by_role("link")).to_have_count(12)

    print("2. Add a simulated application")
    page.get_by_role("navigation").get_by_role("link", name="Applications").click()
    page.get_by_role("button", name="Add application").click()
    page.get_by_label("Name").fill("Fixture Safari")
    page.get_by_label("GitHub repository URL").fill("https://github.com/example/fixture-safari")
    page.get_by_label(re.compile("Simulated application")).check()
    page.get_by_role("button", name="Add application").last.click()
    expect(page.get_by_role("heading", name="Fixture Safari")).to_be_visible()
    expect(page.get_by_text(re.compile("Simulated application: only deterministic fixture evidence"))).to_be_visible()

    print("3. Prepare Release wizard (8 steps)")
    page.get_by_role("link", name="Prepare Release").first.click()
    expect(page.get_by_role("list", name="Wizard progress").locator("li")).to_have_count(8)
    for _ in range(6):
        page.get_by_role("button", name=re.compile("^Next")).click()
    expect(page.get_by_role("heading", name="Prerequisites")).to_be_visible()
    shot(page, out, "desktop-04-wizard-review")
    page.get_by_role("button", name=re.compile("^Next")).click()
    page.get_by_role("button", name="Start release preparation").click()
    page.wait_for_url(re.compile(r"#/workflows/"))

    print("4. Workflow runs to the developer gates")
    expect(page.get_by_role("group", name="Workflow dependency graph")).to_be_visible()
    page.get_by_role("button", name=re.compile("Store listing approval: waiting approval")).wait_for(timeout=90_000)
    page.get_by_role("button", name=re.compile("Compliance confirmation: waiting developer input")).wait_for(timeout=60_000)
    page.get_by_role("button", name=re.compile("Release build and signing: completed")).click()
    expect(page.get_by_role("region", name="Selected step").get_by_text("Simulated", exact=True).first).to_be_visible()
    shot(page, out, "desktop-05-workflow-gates")
    app_match = re.search(r"app=([0-9a-f-]{36})", page.url)
    assert app_match, page.url
    app_id = app_match.group(1)

    print("5. Approve the listing in its owning workspace")
    page.get_by_role("navigation").get_by_role("link", name="Store Listings").click()
    expect(page.get_by_role("region", name="Listing editor")).to_be_visible()
    expect(page.get_by_text(re.compile(r"^\d+/30$")).first).to_be_visible()
    warnings = page.get_by_label("I reviewed the validation warnings")
    if warnings.count():
        warnings.check()
    page.get_by_role("button", name="Approve draft").click()
    expect(page.get_by_text("Approved versions are immutable", exact=False)).to_be_visible(timeout=15_000)
    shot(page, out, "desktop-06-listings")

    print("6. Approve generated assets and order the release selection")
    page.get_by_role("navigation").get_by_role("link", name="Creative Assets").click()
    expect(page.get_by_text("Generated marketing graphic").first).to_be_visible()
    assert page.get_by_text("Actual gameplay screenshot").count() == 0, "simulated run must not claim gameplay screenshots"
    gallery = page.get_by_role("region", name="Asset gallery")
    while gallery.get_by_role("button", name="Approve", exact=True).count():
        button = gallery.get_by_role("button", name="Approve", exact=True).first
        expect(button).to_be_enabled()
        button.click()
        page.wait_for_timeout(300)
    while gallery.get_by_role("button", name="Add to release").count():
        gallery.get_by_role("button", name="Add to release").first.click()
    expect(page.get_by_role("region", name="Release asset order").locator("li")).to_have_count(2)
    page.get_by_role("button", name=re.compile("Move .* 2 up")).click()
    shot(page, out, "desktop-07-assets")

    print("7. Developer confirms compliance (fixture-hosted policy), then approves")
    # The browser session is an HttpOnly cookie: scripts cannot read it and nothing is in storage.
    storage = page.evaluate("() => [document.cookie, JSON.stringify(sessionStorage), JSON.stringify(localStorage)]")
    assert "pp_session" not in storage[0] and "pps_" not in "".join(storage), storage
    # Compliance answers are recorded by a separate non-browser API client (bearer token).
    token = api_token()
    reports = httpx.get(f"{API}/applications/{app_id}/compliance", headers={"Authorization": f"Bearer {token}"}).json()
    complete_compliance(token, app_id, reports[0]["id"])
    page.get_by_role("navigation").get_by_role("link", name="Compliance").click()
    page.reload()
    expect(page.get_by_role("region", name="Compliance checklist")).to_be_visible()
    shot(page, out, "desktop-08-compliance")
    approved = httpx.post(f"{API}/applications/{app_id}/compliance/{reports[0]['id']}/approve", headers={"Authorization": f"Bearer {token}"})
    assert approved.status_code == 200, approved.text

    print("8. Approval inbox: workflow release review")
    page.get_by_role("navigation").get_by_role("link", name="Approvals").click()
    gate = page.get_by_role("article", name="workflow gate approval")
    gate.wait_for(timeout=90_000)
    assert page.get_by_role("button", name=re.compile("approve all", re.IGNORECASE)).count() == 0
    approve = gate.get_by_role("button", name="Approve this workflow gate")
    expect(approve).to_be_disabled()
    shot(page, out, "desktop-09-approvals")
    page.set_viewport_size(MOBILE)
    shot(page, out, "mobile-05-approvals-pending")
    page.set_viewport_size(DESKTOP)
    gate.get_by_role("checkbox").check()
    approve.click()
    expect(page.get_by_text("does not authorize any external action", exact=False).first).to_be_visible()

    print("9. Workflow completes with publishing dry-run checks")
    page.get_by_role("navigation").get_by_role("link", name="Workflows").click()
    page.get_by_role("button", name=re.compile("Publishing dry-run checks: completed")).wait_for(timeout=90_000)
    expect(page.get_by_text("Simulation complete. Simulated outputs can never be published.")).to_be_visible()
    shot(page, out, "desktop-10-workflow-complete")

    print("10. Publishing, builds, overview, activity and settings")
    page.get_by_role("navigation").get_by_role("link", name="Publishing").click()
    expect(page.get_by_text("Simulated applications can never produce a release manifest")).to_be_visible()
    expect(page.get_by_role("region", name="Publishing state machine")).to_be_visible()
    shot(page, out, "desktop-11-publishing")
    page.get_by_role("navigation").get_by_role("link", name="Builds").click()
    expect(page.get_by_text("Real Android build acceptance is", exact=False)).to_be_visible()
    shot(page, out, "desktop-12-builds")
    page.get_by_role("navigation").get_by_role("link", name="Overview").click()
    expect(page.get_by_text("Completed workflows")).to_be_visible()
    shot(page, out, "desktop-01-overview")
    page.get_by_role("navigation").get_by_role("link", name="Applications").click()
    shot(page, out, "desktop-02-applications")
    page.get_by_role("navigation").get_by_role("link", name="Activity and Audit").click()
    expect(page.get_by_role("region", name="Activity timeline")).to_be_visible()
    shot(page, out, "desktop-13-activity")
    page.get_by_role("navigation").get_by_role("link", name="Settings").click()
    expect(page.get_by_role("cell", name="Docker", exact=True)).to_be_visible(timeout=90_000)
    assert PASSWORD not in page.content()
    shot(page, out, "desktop-14-settings")

    print("11. Light theme")
    page.get_by_label("Theme").first.select_option("light")
    page.get_by_role("navigation").get_by_role("link", name="Workflows").click()
    page.wait_for_timeout(500)
    shot(page, out, "desktop-15-workflow-light")
    page.reload()
    assert page.evaluate("() => document.documentElement.getAttribute('data-theme')") == "light", "theme must persist"
    page.get_by_label("Theme").first.select_option("dark")

    print("12. Mobile viewport")
    page.set_viewport_size(MOBILE)
    page.get_by_role("button", name="Open navigation").click()
    page.get_by_role("navigation").get_by_role("link", name="Overview").click()
    shot(page, out, "mobile-01-overview")
    page.get_by_role("button", name="Open navigation").click()
    shot(page, out, "mobile-02-navigation", full_page=False)
    page.get_by_role("navigation").get_by_role("link", name="Workflows").click()
    shot(page, out, "mobile-03-workflow")
    page.get_by_role("button", name="Open navigation").click()
    page.get_by_role("navigation").get_by_role("link", name="Approvals").click()
    shot(page, out, "mobile-04-approvals")
    page.set_viewport_size(DESKTOP)

    print("13. Application switching never shows another application's evidence")
    token = api_token()
    other = httpx.post(
        f"{API}/applications", headers={"Authorization": f"Bearer {token}"},
        json={"name": "Second Fixture", "repository_url": "https://github.com/example/second-fixture", "simulated": True},
    ).json()
    page.reload()
    page.get_by_role("navigation").get_by_role("link", name="Creative Assets").click()
    expect(page.get_by_role("region", name="Asset gallery").locator("figure").first).to_be_visible()
    page.get_by_label("Application").first.select_option(other["id"])
    expect(page.get_by_text("No assets match")).to_be_visible()
    assert page.get_by_role("region", name="Asset gallery").locator("figure").count() == 0
    page.get_by_role("navigation").get_by_role("link", name="Activity and Audit").click()
    # The new application has no history yet: the scoped feed is empty, never the other app's.
    expect(page.get_by_text("No matching activity")).to_be_visible()
    assert "Fixture Safari:" not in page.locator("#main").inner_text()
    shot(page, out, "desktop-16-application-switch")

    print("14. Error recovery")
    failures = {"count": 0}

    def fail_once(route):
        if failures["count"] == 0:
            failures["count"] += 1
            route.fulfill(status=503, content_type="application/json", body='{"detail":"Temporarily unavailable"}')
        else:
            route.continue_()

    page.route("**/api/v1/overview", fail_once)
    page.get_by_role("navigation").get_by_role("link", name="Overview").click()
    expect(page.get_by_role("alert").filter(has_text="Temporarily unavailable")).to_be_visible()
    shot(page, out, "desktop-17-error-state")
    page.get_by_role("button", name="Retry").click()
    expect(page.get_by_text("Artifacts awaiting validation")).to_be_visible()
    page.unroute("**/api/v1/overview")
    failed_responses[:] = [item for item in failed_responses if not item.startswith("503 GET /overview")]

    print("15. Sessions: CSRF, logout invalidation and replay")
    forged = page.evaluate(
        """async api => (await fetch(api + '/applications', {method: 'POST', credentials: 'include',
            headers: {'Content-Type': 'application/json'}, body: JSON.stringify({name: 'x', repository_url: 'https://github.com/x/y'})})).status""",
        API,
    )
    assert forged == 403, f"a write without the CSRF token must be refused, got {forged}"
    cookies = {item["name"]: item["value"] for item in page.context.cookies() if item["name"] == "pp_session"}
    assert cookies and all(item["httpOnly"] for item in page.context.cookies() if item["name"] == "pp_session")
    page.get_by_role("button", name="Sign out", exact=True).click()
    expect(page.get_by_role("form", name="Sign in")).to_be_visible()
    replay = httpx.get(f"{API}/applications", cookies=cookies)
    assert replay.status_code == 401, f"a signed-out session cookie must not be accepted, got {replay.status_code}"
    shot(page, out, "desktop-18-signed-out")
    failed_responses[:] = [item for item in failed_responses if item not in {"403 POST /applications"}]

    assert not external, f"requests left the loopback interface: {sorted(set(external))}"
    unexpected = [item for item in errors if "favicon" not in item and "403" not in item]
    assert not unexpected, f"browser errors: {unexpected}"
    # A missing Google Play connection is reported as 404 by design; anything else is a defect.
    # The first visit checks for an existing cookie session, which is 401 when signed out.
    expected = ("/google-play/connection", "401 GET /auth/session")
    unexpected_http = [item for item in failed_responses if not item.endswith(expected)]
    assert not unexpected_http, f"unexpected HTTP errors: {unexpected_http}"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--screenshots", default=str(REPO / "docs" / "screenshots" / "phase11"))
    args = parser.parse_args()
    out = Path(args.screenshots)
    out.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="pp-e2e-"))
    env = {
        **os.environ,
        "APP_USERNAME": "developer", "APP_PASSWORD": PASSWORD, "APP_AUTH_SECRET": "fixture-auth-secret-that-is-long-enough-01",
        "DATABASE_URL": f"sqlite:///{(work / 'fixture.db').as_posix()}", "CORS_ORIGINS": UI,
        "ORCHESTRATION_STORAGE_DIR": str(work / "orch"), "CREATIVE_ASSET_DIR": str(work / "assets"),
        "BUILD_ARTIFACT_DIR": str(work / "builds"), "SIGNING_PROFILE_DIR": str(work / "signing"),
        "CONSOLE_BROWSER_EVIDENCE_DIR": str(work / "evidence"), "CONSOLE_BROWSER_PROFILE_DIR": str(work / "profiles"),
        "ORCHESTRATION_MIN_FREE_DISK_MB": "0", "AI_MODE": "mock", "GOOGLE_PLAY_MODE": "mock", "GITHUB_TOKEN": "",
        "FIXTURE_API_PORT": str(API_PORT),
    }
    for port in (API_PORT, UI_PORT):
        with socket.socket() as sock:
            if sock.connect_ex(("127.0.0.1", port)) == 0:
                raise SystemExit(f"Port {port} is already in use; stop the stale server so the fresh build is tested")
    npx = shutil.which("npx") or "npx"
    shell = os.name == "nt"
    dist = work / "dist"
    subprocess.run([npx, "vite", "build", "--outDir", str(dist), "--emptyOutDir"], cwd=REPO / "frontend", env={**env, "VITE_API_URL": API}, check=True, shell=shell, stdout=subprocess.DEVNULL)
    api = subprocess.Popen([sys.executable, str(REPO / "frontend" / "e2e" / "fixture_server.py")], cwd=REPO, env=env)
    ui = subprocess.Popen([npx, "vite", "preview", "--outDir", str(dist), "--host", "127.0.0.1", "--port", str(UI_PORT), "--strictPort"], cwd=REPO / "frontend", env=env, shell=shell, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        wait_port(API_PORT)
        wait_port(UI_PORT)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            page = browser.new_page(viewport=DESKTOP, color_scheme="dark")
            page.set_default_timeout(20_000)
            try:
                journey(page, out)
            except Exception:
                page.screenshot(path=str(out / "failure.png"), full_page=True)
                raise
            browser.close()
        print("Dashboard journey passed")
        return 0
    finally:
        # Kill whole process trees first; terminating the shell wrapper first orphans Node.
        for process in (ui, api):
            if os.name == "nt":
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
            else:
                process.terminate()


if __name__ == "__main__":
    sys.exit(main())
