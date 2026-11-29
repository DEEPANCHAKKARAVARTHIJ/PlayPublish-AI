import os

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import inspect

from backend.main import create_app

pytestmark = pytest.mark.skipif(
    not os.getenv("TEST_POSTGRES_URL"), reason="CI PostgreSQL service only"
)


def test_postgres_migration_and_application_records_are_persistent():
    app = create_app(
        database_url=os.environ["TEST_POSTGRES_URL"],
        auth_username="developer",
        auth_password="postgres-test-password",
        auth_secret="postgres-test-secret-that-is-long-enough-0001",
    )
    with TestClient(app) as client:
        token = client.post(
            "/api/v1/auth/login",
            json={"username": "developer", "password": "postgres-test-password"},
        ).json()["access_token"]
        headers = {"Authorization": f"Bearer {token}"}
        created = client.post(
            "/api/v1/applications",
            headers=headers,
            json={
                "name": "Postgres CI",
                "repository_url": "https://github.com/example/postgres-ci",
            },
        )
        assert created.status_code == 201
        assert (
            client.get("/api/v1/applications", headers=headers).json()[0]["id"]
            == created.json()["id"]
        )
        names = set(inspect(app.state.engine).get_table_names())
        assert {
            "repository_connections",
            "analysis_jobs",
            "analysis_reports",
            "evidence_records",
            "detected_dependencies",
            "detected_permissions",
            "compliance_findings",
        } <= names
