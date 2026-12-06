"""Phase 11: cookie sessions, CSRF, revocation, rate limiting and HTTP protections."""

import os
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from backend.database.models import AuthRateLimit, AuthSession
from backend.main import create_app
from backend.security import sessions as store
from backend.settings import settings

PASSWORD = "test-only-password"
SECRET = "test-only-secret-that-is-long-enough-0001"
ORIGIN = "http://localhost:5173"


def make(database_url: str):
    return create_app(
        database_url=database_url,
        auth_username="developer",
        auth_password=PASSWORD,
        auth_secret=SECRET,
        start_analysis_worker=False,
    )


@pytest.fixture
def app(tmp_path):
    return make(f"sqlite:///{(tmp_path / 'auth.db').as_posix()}")


@pytest.fixture
def client(app):
    with TestClient(app) as test_client:
        yield test_client


def browser_login(client, password=PASSWORD, **headers):
    return client.post(
        "/api/v1/auth/login",
        json={"username": "developer", "password": password},
        headers={"Origin": ORIGIN, **headers},
    )


def csrf(response) -> dict:
    return {"X-CSRF-Token": response.json()["csrf_token"], "Origin": ORIGIN}


def create_application(client, headers):
    return client.post(
        "/api/v1/applications",
        headers=headers,
        json={"name": "Session app", "repository_url": "https://github.com/example/session-app"},
    )


def test_cookie_login_is_httponly_and_never_returns_a_bearer_token(client):
    response = browser_login(client)
    assert response.status_code == 200
    body = response.json()
    assert "access_token" not in body and body["csrf_token"]
    cookie = response.headers["set-cookie"]
    assert "pp_session=" in cookie and "HttpOnly" in cookie and "SameSite=strict" in cookie
    assert "Secure" not in cookie  # plain-HTTP loopback development
    assert client.get("/api/v1/applications").status_code == 200
    assert client.get("/api/v1/auth/session").json()["csrf_token"] == body["csrf_token"]


def test_secure_cookie_for_https_deployments(client, monkeypatch):
    monkeypatch.setattr(settings, "session_cookie_secure", "true")
    response = browser_login(client)
    assert "__Host-pp_session=" in response.headers["set-cookie"]
    assert "Secure" in response.headers["set-cookie"]


def test_state_changing_requests_require_csrf_token_and_allowed_origin(client):
    login = browser_login(client)
    assert create_application(client, {"Origin": ORIGIN}).status_code == 403
    assert (
        create_application(client, {"Origin": ORIGIN, "X-CSRF-Token": "0" * 64}).status_code == 403
    )
    wrong_origin = {"X-CSRF-Token": login.json()["csrf_token"], "Origin": "https://evil.example"}
    assert create_application(client, wrong_origin).status_code == 403
    cross_site = {"X-CSRF-Token": login.json()["csrf_token"], "Sec-Fetch-Site": "cross-site"}
    assert create_application(client, cross_site).status_code == 403
    assert create_application(client, csrf(login)).status_code == 201


def test_login_from_disallowed_origin_is_refused(client):
    response = browser_login(client, Origin="https://evil.example")
    assert response.status_code == 403


def test_logout_invalidates_the_session_and_replay_fails(client):
    login = browser_login(client)
    stolen = client.cookies.get("pp_session")
    assert client.post("/api/v1/auth/logout", headers=csrf(login)).status_code == 204
    assert client.get("/api/v1/applications").status_code == 401
    client.cookies.clear()
    client.cookies.set("pp_session", stolen)
    replay = client.get("/api/v1/applications")
    assert replay.status_code == 401 and replay.json()["detail"] == "Session has been signed out"


def test_logout_all_revokes_browser_and_api_sessions(client):
    token = client.post(
        "/api/v1/auth/token", json={"username": "developer", "password": PASSWORD}
    ).json()["access_token"]
    bearer = {"Authorization": f"Bearer {token}"}
    login = browser_login(client)
    result = client.post("/api/v1/auth/logout-all", headers=csrf(login))
    assert result.json()["revoked_sessions"] == 2
    assert client.get("/api/v1/applications", headers=bearer).status_code == 401
    assert client.get("/api/v1/applications").status_code == 401


def test_idle_and_absolute_expiry(app, client):
    browser_login(client)
    with app.state.session_factory() as db:
        db.execute(
            update(AuthSession).values(idle_expires_at=store.utc_now() - timedelta(seconds=1))
        )
        db.commit()
    expired = client.get("/api/v1/applications")
    assert expired.status_code == 401 and "inactivity" in expired.json()["detail"]
    browser_login(client)
    with app.state.session_factory() as db:
        db.execute(
            update(AuthSession)
            .where(AuthSession.revoked_at.is_(None))
            .values(absolute_expires_at=store.utc_now() - timedelta(seconds=1))
        )
        db.commit()
    assert client.get("/api/v1/applications").json()["detail"] == "Session has expired"


def test_rotation_issues_a_new_token_and_retires_the_old_one(app, client):
    login = browser_login(client)
    old = client.cookies.get("pp_session")
    rotated = client.post("/api/v1/auth/session/rotate", headers=csrf(login))
    assert rotated.status_code == 200
    assert rotated.json()["csrf_token"] != login.json()["csrf_token"]
    new = client.cookies.get("pp_session")
    assert new != old
    # The old token keeps working only during the short grace period.
    with app.state.session_factory() as db:
        db.execute(
            update(AuthSession)
            .where(AuthSession.token_hash == store.token_hash(old))
            .values(rotated_at=store.utc_now() - timedelta(minutes=5))
        )
        db.commit()
    client.cookies.clear()
    client.cookies.set("pp_session", old)
    assert client.get("/api/v1/applications").status_code == 401
    client.cookies.clear()
    client.cookies.set("pp_session", new)
    assert client.get("/api/v1/applications").status_code == 200
    # A rotated session cannot be rotated a second time.
    client.cookies.clear()
    client.cookies.set("pp_session", old)
    assert client.post("/api/v1/auth/session/rotate", headers=csrf(login)).status_code == 401


def test_login_replaces_a_presented_session(app, client):
    browser_login(client)
    first = client.cookies.get("pp_session")
    browser_login(client)
    with app.state.session_factory() as db:
        record = db.scalar(
            select(AuthSession).where(AuthSession.token_hash == store.token_hash(first))
        )
    assert record.revoked_reason == "replaced_by_login"


def test_api_tokens_are_refused_to_browsers_and_never_read_from_cookies(client):
    refused = client.post(
        "/api/v1/auth/token",
        json={"username": "developer", "password": PASSWORD},
        headers={"Origin": ORIGIN},
    )
    assert refused.status_code == 403
    token = client.post(
        "/api/v1/auth/token", json={"username": "developer", "password": PASSWORD}
    ).json()["access_token"]
    client.cookies.set("pp_session", token)
    assert client.get("/api/v1/applications").status_code == 401
    # A browser cookie value is not accepted as a bearer token either.
    client.cookies.clear()
    browser_login(client)
    cookie = client.cookies.get("pp_session")
    client.cookies.clear()
    assert (
        client.get(
            "/api/v1/applications", headers={"Authorization": f"Bearer {cookie}"}
        ).status_code
        == 401
    )
    # Bearer requests need no CSRF token because nothing is sent ambiently.
    assert create_application(client, {"Authorization": f"Bearer {token}"}).status_code == 201


def test_api_tokens_can_be_disabled(client, monkeypatch):
    token = client.post(
        "/api/v1/auth/token", json={"username": "developer", "password": PASSWORD}
    ).json()["access_token"]
    monkeypatch.setattr(settings, "api_token_auth_enabled", False)
    assert (
        client.get("/api/v1/applications", headers={"Authorization": f"Bearer {token}"}).status_code
        == 401
    )
    assert (
        client.post(
            "/api/v1/auth/token", json={"username": "developer", "password": PASSWORD}
        ).status_code
        == 404
    )


def test_errors_are_identical_for_unknown_users_and_wrong_passwords(client):
    unknown = client.post("/api/v1/auth/token", json={"username": "nobody", "password": "x" * 12})
    wrong = client.post("/api/v1/auth/token", json={"username": "developer", "password": "x" * 12})
    assert unknown.status_code == wrong.status_code == 401
    assert unknown.json() == wrong.json() == {"detail": "Invalid username or password"}


def test_username_variation_shares_the_client_limit(client):
    for index in range(settings.login_client_limit):
        response = client.post(
            "/api/v1/auth/token", json={"username": f"user-{index}", "password": "x" * 12}
        )
        assert response.status_code == 401
    blocked = client.post("/api/v1/auth/token", json={"username": "another", "password": "x"})
    assert blocked.status_code == 429 and int(blocked.headers["Retry-After"]) > 0
    # Even the correct password is refused until the window ends (no oracle).
    assert (
        client.post(
            "/api/v1/auth/token", json={"username": "developer", "password": PASSWORD}
        ).status_code
        == 429
    )


def test_forwarded_for_is_ignored_unless_the_proxy_is_trusted(client, monkeypatch):
    for index in range(settings.login_client_limit):
        client.post(
            "/api/v1/auth/token",
            json={"username": "developer", "password": "wrong-password"},
            headers={"X-Forwarded-For": f"203.0.113.{index}"},
        )
    spoofed = client.post(
        "/api/v1/auth/token",
        json={"username": "developer", "password": PASSWORD},
        headers={"X-Forwarded-For": "198.51.100.7"},
    )
    assert spoofed.status_code == 429
    monkeypatch.setattr(settings, "trusted_proxies", "testclient")  # not an IP: still untrusted
    assert (
        client.post(
            "/api/v1/auth/token",
            json={"username": "developer", "password": PASSWORD},
            headers={"X-Forwarded-For": "198.51.100.7"},
        ).status_code
        == 429
    )


def test_account_lockout_cannot_deny_a_recognised_developer_browser(app, client, monkeypatch):
    first = browser_login(client)
    assert first.status_code == 200
    device = client.cookies.get("pp_device")
    assert device
    monkeypatch.setattr(
        store, "client_ip", lambda request: request.headers.get("x-test-ip", "10.0.0.1")
    )
    # A distributed attacker exhausts the account-wide bucket from many addresses.
    for index in range(settings.login_account_limit):
        with TestClient(app) as attacker:
            attacker.post(
                "/api/v1/auth/token",
                json={"username": "developer", "password": "wrong-password"},
                headers={"x-test-ip": f"192.0.2.{index % 250}-{index}"},
            )
    with TestClient(app) as stranger:
        locked = stranger.post(
            "/api/v1/auth/token",
            json={"username": "developer", "password": PASSWORD},
            headers={"x-test-ip": "198.51.100.200"},
        )
        assert locked.status_code == 429
    # The developer's own browser (valid device cookie) still signs in.
    client.cookies.clear()
    client.cookies.set("pp_device", device)
    assert browser_login(client, **{"x-test-ip": "198.51.100.201"}).status_code == 200


def test_rate_limit_records_are_bounded_and_cleaned(app, client):
    for index in range(30):
        client.post("/api/v1/auth/token", json={"username": f"u{index}", "password": "x"})
    with app.state.session_factory() as db:
        buckets = db.scalars(select(AuthRateLimit.bucket)).all()
        assert len(buckets) <= 2  # one client bucket plus the shared unknown-user bucket
        db.execute(
            update(AuthRateLimit).values(window_ends_at=store.utc_now() - timedelta(seconds=1))
        )
        db.commit()
        assert store.cleanup_rate_limits(db) == len(buckets)


def _concurrent_reservations(session_factory, limit=5, workers=24):
    bucket = store.Bucket("c:concurrency-test", limit, 300)

    def attempt(_):
        with session_factory() as db:
            return store.reserve_attempt(db, bucket)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(attempt, range(workers)))
    return [result for result in results if result is None], results


def test_concurrent_login_reservations_never_exceed_the_limit_sqlite(app, client):
    granted, results = _concurrent_reservations(app.state.session_factory)
    assert len(granted) == 5 and len(results) == 24


def test_concurrent_login_requests_are_limited(client):
    def attempt(_):
        return client.post(
            "/api/v1/auth/token", json={"username": "developer", "password": "wrong-password"}
        ).status_code

    with ThreadPoolExecutor(max_workers=16) as pool:
        codes = list(pool.map(attempt, range(30)))
    assert codes.count(401) == settings.login_client_limit
    assert codes.count(429) == 30 - settings.login_client_limit


@pytest.mark.skipif(not os.getenv("TEST_POSTGRES_URL"), reason="CI PostgreSQL service only")
def test_concurrent_login_reservations_never_exceed_the_limit_postgres():
    app = make(os.environ["TEST_POSTGRES_URL"])
    with TestClient(app):
        with app.state.session_factory() as db:
            db.execute(AuthRateLimit.__table__.delete())
            db.commit()
        granted, _ = _concurrent_reservations(app.state.session_factory, limit=7, workers=32)
        assert len(granted) == 7


def test_security_headers_trusted_hosts_body_limits_and_docs(client):
    response = client.get("/api/v1/health")
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["cache-control"] == "no-store"
    assert client.get("/api/v1/health", headers={"Host": "evil.example"}).status_code == 400
    huge = client.post(
        "/api/v1/auth/token",
        content=b"{" + b" " * (3 * 1024 * 1024) + b"}",
        headers={"Content-Type": "application/json"},
    )
    assert huge.status_code == 413
    assert client.get("/api/openapi.json").status_code == 404
    assert client.get("/docs").status_code == 404


def test_cors_allows_only_configured_origins_with_credentials(client):
    allowed = client.options(
        "/api/v1/applications",
        headers={"Origin": ORIGIN, "Access-Control-Request-Method": "POST"},
    )
    assert allowed.headers["access-control-allow-origin"] == ORIGIN
    assert allowed.headers["access-control-allow-credentials"] == "true"
    denied = client.options(
        "/api/v1/applications",
        headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "POST"},
    )
    assert "access-control-allow-origin" not in denied.headers
