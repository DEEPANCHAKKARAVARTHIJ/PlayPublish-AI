"""Phase 11 Task 12: activity history pagination, filtering and database-side search."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from backend.database.models import (
    AnalysisJob,
    Application,
    BuildJob,
    RepositoryConnection,
    SanitizedAuditLog,
)
from backend.main import create_app

BASE = datetime(2026, 12, 1, tzinfo=UTC)


@pytest.fixture
def env(tmp_path):
    app = create_app(
        database_url=f"sqlite:///{(tmp_path / 'activity.db').as_posix()}",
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
        with app.state.session_factory() as db:
            for a in range(2):
                application = Application(name=f"Game {a}", repository_url=f"https://github.com/x/{a}")
                db.add(application)
                db.flush()
                ids.append(application.id)
                repo = RepositoryConnection(
                    application_id=application.id, owner="x", repository=str(a),
                    visibility="public", default_branch="main", repository_size_kb=1,
                )
                db.add(repo)
                db.flush()
                for j in range(60):
                    # Identical timestamps across sources exercise tie-breaking.
                    at = BASE + timedelta(minutes=j // 3)
                    db.add(AnalysisJob(
                        application_id=application.id, repository_connection_id=repo.id,
                        branch="main", commit_sha=f"{j:040x}", attempt_index=j + 1,
                        status="failed" if j == 2 else "completed", created_at=at, updated_at=at,
                    ))
                    db.add(BuildJob(
                        application_id=application.id, repository_connection_id=repo.id,
                        branch="main", commit_sha=f"{j:040x}", module_path=":app",
                        variant="release", build_type="aab", attempt_index=j + 1,
                        status="completed", created_at=at, updated_at=at,
                    ))
                    db.add(SanitizedAuditLog(
                        application_id=application.id, actor="developer",
                        action="console_browser_action" if j % 2 else "publishing_operation",
                        state="completed", created_at=at,
                    ))
            db.commit()
        yield client, headers, ids


def _all_pages(client, headers, query="", limit=25):
    seen, cursor, pages = [], None, 0
    while True:
        url = f"/api/v1/activity?limit={limit}{query}" + (f"&cursor={cursor}" if cursor else "")
        body = client.get(url, headers=headers).json()
        seen.extend(body["records"])
        pages += 1
        cursor = body["next_cursor"]
        if not cursor:
            return seen, pages


def test_cursor_pagination_returns_every_record_once_in_order(env):
    client, headers, _ids = env
    records, pages = _all_pages(client, headers)
    assert len(records) == 2 * 60 * 3 and pages == 15
    assert len({item["id"] for item in records}) == len(records)
    keys = [(item["at"], item["id"]) for item in records]
    assert keys == sorted(keys, reverse=True)


def test_filters_and_search_run_in_the_database(env):
    client, headers, ids = env
    scoped, _ = _all_pages(client, headers, f"&application_id={ids[0]}")
    assert len(scoped) == 180 and {item["application_id"] for item in scoped} == {ids[0]}
    builds, _ = _all_pages(client, headers, "&category=build")
    assert len(builds) == 120 and {item["category"] for item in builds} == {"build"}
    browser, _ = _all_pages(client, headers, "&category=browser")
    assert len(browser) == 60 and all(item["kind"].startswith("console_") for item in browser)
    # The only failed analysis is the oldest-but-two record; a search must still find it
    # (the old implementation only searched the newest window of each source).
    failed = client.get("/api/v1/activity?limit=5&q=failed", headers=headers).json()["records"]
    assert len(failed) == 2 and all("failed" in item["summary"] for item in failed)
    by_name = client.get("/api/v1/activity?limit=500&q=Game%201", headers=headers).json()["records"]
    assert by_name and {item["application_id"] for item in by_name} == {ids[1]}


def test_invalid_cursor_and_category_are_rejected(env):
    client, headers, _ids = env
    assert client.get("/api/v1/activity?cursor=not-a-cursor", headers=headers).status_code == 422
    assert client.get("/api/v1/activity?category=bogus", headers=headers).status_code == 422


def test_export_pages_through_full_history_and_stays_redacted(env):
    client, headers, _ids = env
    exported = client.get("/api/v1/activity/export?format=json", headers=headers).json()
    assert len(exported["records"]) == 360
    assert "Sanitized" in exported["notice"]
