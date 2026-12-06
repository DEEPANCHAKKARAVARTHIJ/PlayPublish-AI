"""Phase 11 Task 11: backup, verification, restore, integrity and conservative cleanup."""

from __future__ import annotations

import json
import sqlite3
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from backend import maintenance
from backend.database.models import AuthRateLimit, AuthSession
from backend.main import create_app
from backend.security.sessions import utc_now


@pytest.fixture
def populated(tmp_path):
    database = tmp_path / "live.db"
    url = f"sqlite:///{database.as_posix()}"
    app = create_app(
        database_url=url,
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
        for index in range(3):
            client.post(
                "/api/v1/applications",
                headers=headers,
                json={"name": f"Backup {index}", "repository_url": f"https://github.com/x/b{index}"},
            )
        yield url, database, tmp_path, app


def test_backup_verify_and_restore_round_trip(populated):
    url, _database, tmp_path, _app = populated
    backup = maintenance.backup(url, tmp_path / "backups")
    manifest = json.loads(backup.with_suffix(".json").read_text())
    assert manifest["integrity_check"] == "ok" and manifest["table_counts"]["applications"] == 3
    assert manifest["alembic_revision"] == maintenance.integrity(url)["migration_head"]
    assert maintenance.verify(backup)["valid"] is True
    restored = maintenance.restore(backup, f"sqlite:///{(tmp_path / 'restored.db').as_posix()}")
    with sqlite3.connect(restored) as connection:
        names = sorted(row[0] for row in connection.execute("SELECT name FROM applications"))
    assert names == ["Backup 0", "Backup 1", "Backup 2"]
    # A restored database starts the API normally (migrations are already at head).
    report = maintenance.integrity(f"sqlite:///{restored.as_posix()}")
    assert report["integrity_check"] == "ok" and report["migration_up_to_date"] is True


def test_backups_contain_no_session_tokens_or_secret_values(populated):
    url, _database, tmp_path, _app = populated
    backup = maintenance.backup(url, tmp_path / "backups")
    raw = backup.read_bytes()
    assert b"test-only-password" not in raw
    assert b"test-only-secret-that-is-long-enough" not in raw
    assert b"ppa_" not in raw  # only SHA-256 hashes of session tokens are stored


def test_tampered_backup_fails_verification_and_is_never_restored(populated):
    url, _database, tmp_path, _app = populated
    backup = maintenance.backup(url, tmp_path / "backups")
    with sqlite3.connect(backup) as connection:
        connection.execute("DELETE FROM applications")
    result = maintenance.verify(backup)
    assert result["valid"] is False and "checksum mismatch" in result["problems"]
    with pytest.raises(SystemExit):
        maintenance.restore(backup, f"sqlite:///{(tmp_path / 'never.db').as_posix()}")
    assert not (tmp_path / "never.db").exists()


def test_restore_never_overwrites_an_existing_database(populated):
    url, database, tmp_path, _app = populated
    backup = maintenance.backup(url, tmp_path / "backups")
    with pytest.raises(SystemExit, match="Refusing to overwrite"):
        maintenance.restore(backup, url)
    assert database.is_file()


def test_cleanup_is_a_dry_run_by_default_and_removes_only_expired_auth_state(populated):
    url, _database, _tmp, app = populated
    with app.state.session_factory() as db:
        db.query(AuthSession).update({"absolute_expires_at": utc_now() - timedelta(days=3)})
        db.add(AuthRateLimit(bucket="c:old", attempts=3, window_started_at=utc_now() - timedelta(hours=2),
                             window_ends_at=utc_now() - timedelta(hours=1)))
        db.commit()
    dry = maintenance.cleanup(url, apply=False)
    assert dry["expired_sessions"] == 1 and dry["expired_rate_limit_windows"] == 1
    assert "removed_sessions" not in dry
    applied = maintenance.cleanup(url, apply=True)
    assert applied["removed_sessions"] == 1 and applied["removed_rate_limit_windows"] == 1
    with app.state.session_factory() as db:
        assert db.query(AuthSession).count() == 0


def test_reset_login_limits_recovers_a_locked_out_administrator(populated):
    url, _database, _tmp, app = populated
    with app.state.session_factory() as db:
        db.add(AuthRateLimit(bucket="a:locked", attempts=50, window_started_at=utc_now(),
                             window_ends_at=utc_now() + timedelta(minutes=10)))
        db.commit()
    assert maintenance.reset_login_limits(url) == 1


def test_cli_reports_integrity_as_json(populated, capsys):
    url, _database, _tmp, _app = populated
    assert maintenance.main(["--database-url", url, "integrity"]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["migration_up_to_date"] is True
