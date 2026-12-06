import hashlib
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.orm import Session

from backend.database.models import (
    Approval,
    BuildArtifact,
    BuildJob,
    RepositoryConnection,
    WorkflowEvent,
)
from backend.main import create_app


@pytest.fixture
def client(tmp_path):
    database_file = tmp_path / "phase-1.1-test.db"
    application = create_app(
        database_url=f"sqlite:///{database_file.as_posix()}",
        auth_username="developer",
        auth_password="test-only-password",
        auth_secret="test-only-secret-that-is-long-enough-0001",
    )
    with TestClient(application) as test_client:
        yield test_client


@pytest.fixture
def headers(client):
    result = client.post(
        "/api/v1/auth/token",
        json={"username": "developer", "password": "test-only-password"},
    )
    assert result.status_code == 200
    return {"Authorization": f"Bearer {result.json()['access_token']}"}


def create_app_record(client, headers, repository_url="https://github.com/example/sample-game"):
    result = client.post(
        "/api/v1/applications",
        headers=headers,
        json={"name": "Sample game", "repository_url": repository_url},
    )
    assert result.status_code == 201, result.text
    return result.json()


def test_signing_profile_requires_explicit_approvals_and_never_returns_secret_values(
    client, headers, monkeypatch
):
    from backend.settings import settings

    monkeypatch.setenv("PLAYPUBLISH_SIGNING_TEST_STORE", "not-returned-store-secret")
    monkeypatch.setenv("PLAYPUBLISH_SIGNING_TEST_KEY", "not-returned-key-secret")
    app_record = create_app_record(client, headers)
    monkeypatch.setattr(
        settings,
        "signing_secret_bindings",
        json.dumps(
            {
                "PLAYPUBLISH_SIGNING_TEST_STORE": [app_record["id"]],
                "PLAYPUBLISH_SIGNING_TEST_KEY": [app_record["id"]],
            }
        ),
    )
    base = f"/api/v1/applications/{app_record['id']}/signing-profiles"
    created = client.post(
        base,
        headers=headers,
        json={
            "name": "Test upload key",
            "key_alias": "upload",
            "store_password_env": "PLAYPUBLISH_SIGNING_TEST_STORE",
            "key_password_env": "PLAYPUBLISH_SIGNING_TEST_KEY",
            "test_only": True,
        },
    )
    assert created.status_code == 201, created.text
    profile = created.json()
    assert profile["keystore_configured"] is False
    assert "PLAYPUBLISH_SIGNING_TEST_STORE" not in created.text
    assert "not-returned" not in created.text
    approval = client.post(
        f"{base}/{profile['id']}/approve-key-generation",
        headers=headers,
        json={"approved": True},
    )
    assert approval.status_code == 200
    assert approval.json()["key_generation_approved"] is True
    assert approval.json()["production_approved"] is False
    monkeypatch.setattr(
        "backend.api.routes.generate_keystore",
        lambda path, alias, store_ref, key_ref, scope: path.write_bytes(b"test key material") and "a" * 64,
    )
    generated = client.post(f"{base}/{profile['id']}/generate", headers=headers)
    assert generated.status_code == 200, generated.text
    assert generated.json()["keystore_configured"] is True
    assert "not-returned" not in generated.text
    production = client.post(
        f"{base}/{profile['id']}/approve-production",
        headers=headers,
        json={"approved": True},
    )
    assert production.status_code == 409


def test_artifact_download_checks_job_application_and_sha256(
    client, headers, monkeypatch, tmp_path
):
    from backend.settings import settings

    app_record = create_app_record(client, headers)
    other_app = create_app_record(
        client, headers, repository_url="https://github.com/example/other-game"
    )
    monkeypatch.setattr(settings, "build_artifact_dir", str(tmp_path / "artifacts"))
    artifact_data = b"immutable artifact bytes"
    digest = hashlib.sha256(artifact_data).hexdigest()
    relative = f"{app_record['id']}/job-123/{digest}/game.apk"
    path = tmp_path / "artifacts" / relative
    path.parent.mkdir(parents=True)
    path.write_bytes(artifact_data)
    with Session(client.app.state.session_factory.kw["bind"]) as session:
        connection = RepositoryConnection(
            application_id=app_record["id"],
            owner="example",
            repository="sample-game",
            visibility="public",
            default_branch="main",
            repository_size_kb=1,
        )
        session.add(connection)
        session.flush()
        job = BuildJob(
            id="job-123",
            application_id=app_record["id"],
            repository_connection_id=connection.id,
            branch="main",
            commit_sha="a" * 40,
            variant="debug",
            build_type="apk",
            status="completed",
        )
        session.add(job)
        session.flush()
        artifact = BuildArtifact(
            job_id=job.id,
            artifact_type="apk",
            relative_path=relative,
            sha256=digest,
            size_bytes=len(artifact_data),
            signed=False,
            validation={},
        )
        session.add(artifact)
        session.commit()
        artifact_id = artifact.id

    url = f"/api/v1/applications/{app_record['id']}/builds/job-123/artifacts/{artifact_id}"
    response = client.get(url, headers=headers)
    assert response.status_code == 200
    assert response.content == artifact_data
    assert (
        client.get(
            f"/api/v1/applications/{other_app['id']}/builds/job-123/artifacts/{artifact_id}",
            headers=headers,
        ).status_code
        == 404
    )
    path.write_bytes(b"tampered")
    assert client.get(url, headers=headers).status_code == 409


def test_api_requires_login_and_login_issues_a_valid_bearer_token(client, headers):
    assert client.get("/api/v1/applications").status_code == 401
    assert client.get("/api/v1/applications", headers=headers).status_code == 200
    assert client.get("/api/v1/health").status_code == 200
    invalid_login = client.post(
        "/api/v1/auth/token", json={"username": "developer", "password": "wrong"}
    )
    assert invalid_login.status_code == 401


def test_login_rate_limit_applies_after_repeated_failures(client):
    from backend.settings import settings

    for _ in range(settings.login_client_limit):
        response = client.post(
            "/api/v1/auth/token", json={"username": "limited-user", "password": "wrong"}
        )
        assert response.status_code == 401
    blocked = client.post(
        "/api/v1/auth/token", json={"username": "limited-user", "password": "wrong"}
    )
    assert blocked.status_code == 429
    assert int(blocked.headers["Retry-After"]) > 0


def test_mock_workflow_persists_ordered_steps_and_auth_derived_approval_identity(client, headers):
    app_record = create_app_record(client, headers)
    started = client.post(
        f"/api/v1/applications/{app_record['id']}/workflows/mock-publish",
        headers=headers,
        json={"idempotency_key": "sample-run-0001"},
    )
    assert started.status_code == 202
    workflow = started.json()
    assert workflow["status"] == "waiting_approval"
    assert [step["order_index"] for step in workflow["steps"]] == [0, 1, 2, 3]
    assert [step["name"] for step in workflow["steps"]] == [
        "analyze_project",
        "build_bundle",
        "validate_compliance",
        "prepare_release",
    ]

    approval = workflow["approvals"][0]
    decision = client.post(
        f"/api/v1/workflows/{workflow['id']}/approvals/{approval['id']}",
        headers=headers,
        json={"approved": False},
    )
    assert decision.status_code == 200
    assert decision.json()["status"] == "failed"
    with Session(client.app.state.session_factory.kw["bind"]) as session:
        stored = session.scalar(select(Approval).where(Approval.id == approval["id"]))
        assert stored.decided_by == "developer"


def test_approval_rejects_client_supplied_identity(client, headers):
    app_record = create_app_record(client, headers)
    workflow = client.post(
        f"/api/v1/applications/{app_record['id']}/workflows/mock-publish",
        headers=headers,
        json={"idempotency_key": "sample-run-0002"},
    ).json()
    approval = workflow["approvals"][0]
    response = client.post(
        f"/api/v1/workflows/{workflow['id']}/approvals/{approval['id']}",
        headers=headers,
        json={"approved": True, "decided_by": "spoofed-user"},
    )
    assert response.status_code == 422


def test_concurrent_duplicate_workflow_requests_resolve_to_one_run(client, headers):
    app_record = create_app_record(client, headers)
    url = f"/api/v1/applications/{app_record['id']}/workflows/mock-publish"
    payload = {"idempotency_key": "racing-run-0001"}
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(
            pool.map(lambda _: client.post(url, headers=headers, json=payload), range(2))
        )
    assert [response.status_code for response in responses] == [202, 202]
    assert responses[0].json()["id"] == responses[1].json()["id"]


def test_idempotency_key_rejects_conflicting_payloads(client, headers):
    app_record = create_app_record(client, headers)
    url = f"/api/v1/applications/{app_record['id']}/workflows/mock-publish"
    first = client.post(
        url, headers=headers, json={"idempotency_key": "payload-key-0001", "mode": "manual"}
    )
    second = client.post(
        url,
        headers=headers,
        json={"idempotency_key": "payload-key-0001", "mode": "autonomous_preparation"},
    )
    assert first.status_code == 202
    assert second.status_code == 409


def test_concurrent_approval_transition_is_atomic(client, headers):
    app_record = create_app_record(client, headers)
    workflow = client.post(
        f"/api/v1/applications/{app_record['id']}/workflows/mock-publish",
        headers=headers,
        json={"idempotency_key": "racing-approval-001"},
    ).json()
    approval = workflow["approvals"][0]
    url = f"/api/v1/workflows/{workflow['id']}/approvals/{approval['id']}"
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(
            pool.map(
                lambda approved: client.post(url, headers=headers, json={"approved": approved}),
                [True, False],
            )
        )
    assert sorted(response.status_code for response in responses) == [200, 409]
    with Session(client.app.state.session_factory.kw["bind"]) as session:
        assert (
            len(
                session.scalars(
                    select(WorkflowEvent).where(WorkflowEvent.workflow_id == workflow["id"])
                ).all()
            )
            == 2
        )


@pytest.mark.parametrize(
    "repository_url",
    [
        "http://github.com/owner/repo",
        "https://github.com.evil.test/owner/repo",
        "https://user:token@github.com/owner/repo",
        "https://github.com/owner/repo/tree/main",
        "https://github.com/owner/%2e%2e",
        "https://github.com/owner/..",
        "https://github.com/owner/repo..name",
        "https://github.com/owner/repo?token=secret",
        "https://github.com/owner/repo////",
        "https://github.com/owner%2frepo",
        "https://github.com:8443/owner/repo",
    ],
)
def test_repository_url_validation_rejects_noncanonical_or_unsafe_urls(
    client, headers, repository_url
):
    response = client.post(
        "/api/v1/applications",
        headers=headers,
        json={"name": "Bad URL", "repository_url": repository_url},
    )
    assert response.status_code == 422


def test_repository_url_is_canonicalized(client, headers):
    app_record = create_app_record(client, headers, "https://github.com/example/sample-game.git")
    assert app_record["repository_url"] == "https://github.com/example/sample-game"


def test_test_client_uses_a_private_temp_database_and_preserves_sentinel(tmp_path):
    sentinel_db = tmp_path / "application.sqlite3"
    with sqlite3.connect(sentinel_db) as connection:
        connection.execute("CREATE TABLE sentinel (value TEXT NOT NULL)")
        connection.execute("INSERT INTO sentinel VALUES ('preserve-me')")
    before = hashlib.sha256(sentinel_db.read_bytes()).hexdigest()
    test_db = tmp_path / "isolated-test.sqlite3"
    application = create_app(
        database_url=f"sqlite:///{test_db.as_posix()}",
        auth_username="developer",
        auth_password="test-only-password",
        auth_secret="test-only-secret-that-is-long-enough-0002",
    )
    with TestClient(application) as isolated_client:
        assert isolated_client.app.state.database_url == f"sqlite:///{test_db.as_posix()}"
        assert isolated_client.get("/api/v1/health").status_code == 200
    assert hashlib.sha256(sentinel_db.read_bytes()).hexdigest() == before


def test_alembic_adopts_phase1_schema_without_dropping_existing_records(tmp_path):
    legacy_db = tmp_path / "legacy-phase1.sqlite3"
    with sqlite3.connect(legacy_db) as connection:
        connection.executescript(
            """
            CREATE TABLE applications (
              id VARCHAR(36) PRIMARY KEY, name VARCHAR(120) NOT NULL,
              repository_url VARCHAR(500) NOT NULL, package_name VARCHAR(255),
              version_name VARCHAR(80), version_code INTEGER, created_at DATETIME NOT NULL
            );
            CREATE TABLE workflow_runs (
              id VARCHAR(36) PRIMARY KEY, application_id VARCHAR(36) NOT NULL,
              kind VARCHAR(80) NOT NULL, mode VARCHAR(32) NOT NULL, status VARCHAR(32) NOT NULL,
              current_step VARCHAR(80), idempotency_key VARCHAR(160) NOT NULL,
              attempt_count INTEGER NOT NULL, created_at DATETIME NOT NULL, updated_at DATETIME NOT NULL,
              CONSTRAINT uq_workflow_idempotency_key UNIQUE (idempotency_key)
            );
            CREATE TABLE workflow_steps (
              id VARCHAR(36) PRIMARY KEY, workflow_id VARCHAR(36) NOT NULL,
              name VARCHAR(80) NOT NULL, status VARCHAR(32) NOT NULL, output JSON,
              error TEXT, completed_at DATETIME
            );
            INSERT INTO applications VALUES
              ('app-old', 'Old game', 'https://github.com/example/old-game', NULL, NULL, NULL, '2026-01-01');
            INSERT INTO workflow_runs VALUES
              ('run-old', 'app-old', 'mock_publish_preparation', 'manual', 'waiting_approval',
               'human_approval', 'legacy-key-01', 1, '2026-01-01', '2026-01-01');
            INSERT INTO workflow_steps VALUES
              ('step-build', 'run-old', 'build_bundle', 'succeeded', NULL, NULL, '2026-01-01'),
              ('step-analyze', 'run-old', 'analyze_project', 'succeeded', NULL, NULL, '2026-01-01');
            """
        )
    application = create_app(
        database_url=f"sqlite:///{legacy_db.as_posix()}",
        auth_username="developer",
        auth_password="test-only-password",
        auth_secret="test-only-secret-that-is-long-enough-0003",
    )
    with TestClient(application):
        pass
    engine = create_engine(f"sqlite:///{legacy_db.as_posix()}")
    inspector = inspect(engine)
    assert "alembic_version" in inspector.get_table_names()
    assert "order_index" in {column["name"] for column in inspector.get_columns("workflow_steps")}
    assert any(
        constraint["column_names"] == ["application_id", "idempotency_key"]
        for constraint in inspector.get_unique_constraints("workflow_runs")
    )
    with engine.connect() as connection:
        assert (
            connection.exec_driver_sql(
                "SELECT name FROM applications WHERE id='app-old'"
            ).scalar_one()
            == "Old game"
        )
        assert (
            connection.exec_driver_sql(
                "SELECT idempotency_key FROM workflow_runs WHERE id='run-old'"
            ).scalar_one()
            == "legacy-key-01"
        )
        assert connection.exec_driver_sql(
            "SELECT request_fingerprint FROM workflow_runs WHERE id='run-old'"
        ).scalar_one()
        migrated_steps = connection.exec_driver_sql(
            "SELECT name, order_index FROM workflow_steps WHERE workflow_id='run-old' ORDER BY order_index"
        ).all()
        assert migrated_steps == [("analyze_project", 0), ("build_bundle", 1)]
    engine.dispose()
