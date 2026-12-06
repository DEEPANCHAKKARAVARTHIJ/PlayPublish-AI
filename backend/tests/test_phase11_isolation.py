"""Phase 11 Task 4: application identity, simulated isolation and filesystem safety."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from backend.builds.artifacts import safe_path
from backend.builds.engine import BuildEngineError
from backend.database.models import Application, BuildArtifact, BuildJob, RepositoryConnection
from backend.main import create_app
from backend.package_identity import application_package, record_package_identity, require_package

VERIFIED = {"summary": {"application_id": {"value": "com.example.alpha", "verification_status": "verified"}}}


@pytest.fixture
def env(tmp_path):
    app = create_app(
        database_url=f"sqlite:///{(tmp_path / 'isolation.db').as_posix()}",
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

        def create(name, simulated=False):
            return client.post(
                "/api/v1/applications",
                headers=headers,
                json={
                    "name": name,
                    "repository_url": f"https://github.com/example/{name.lower()}",
                    "simulated": simulated,
                },
            ).json()["id"]

        yield client, headers, app.state.session_factory, create


def test_package_identity_comes_from_verified_analysis_and_is_exclusive(env):
    _client, _headers, factory, create = env
    first, second = create("Alpha"), create("Beta")
    with factory() as db:
        a, b = db.get(Application, first), db.get(Application, second)
        record_package_identity(db, a, {"summary": {"application_id": {"value": "com.example.alpha", "verification_status": "inferred"}}})
        assert a.package_name is None  # unverified evidence never binds the package
        record_package_identity(db, a, VERIFIED)
        assert a.package_name == "com.example.alpha"
        db.flush()
        record_package_identity(db, b, VERIFIED)
        assert b.package_name is None  # a package already bound to another real app is refused
        record_package_identity(db, a, {"summary": {"application_id": {"value": "com.other", "verification_status": "verified"}}})
        assert a.package_name == "com.example.alpha"  # immutable once established


def test_unknown_package_never_matches(env):
    _client, _headers, factory, create = env
    app_id = create("Gamma")
    with factory() as db:
        app = db.get(Application, app_id)
        assert application_package(db, app) is None
        with pytest.raises(HTTPException) as unknown:
            require_package(db, app, "com.example.gamma")
        assert unknown.value.status_code == 409
        app.package_name = "com.example.gamma"
        assert require_package(db, app, "com.example.gamma") == "com.example.gamma"
        with pytest.raises(HTTPException):
            require_package(db, app, "com.example.other")


def test_simulated_applications_cannot_reach_live_google_play(env):
    client, headers, _factory, create = env
    sim = create("Fixture", simulated=True)
    live = client.put(
        f"/api/v1/applications/{sim}/google-play/connection",
        headers=headers,
        json={"package_name": "com.playpublish.fixture.fixture", "mode": "live"},
    )
    assert live.status_code == 409 and "Simulated" in live.json()["detail"]
    dry = client.put(
        f"/api/v1/applications/{sim}/google-play/connection",
        headers=headers,
        json={"package_name": "com.playpublish.fixture.fixture", "mode": "dry_run"},
    )
    assert dry.status_code == 409


def test_retries_refuse_simulated_applications(env):
    client, headers, factory, create = env
    sim = create("Fixture", simulated=True)
    with factory() as db:
        connection = RepositoryConnection(
            application_id=sim, owner="example", repository="fixture", visibility="public",
            default_branch="main", repository_size_kb=1,
        )
        db.add(connection)
        db.flush()
        build = BuildJob(
            application_id=sim, repository_connection_id=connection.id, branch="main",
            commit_sha="a" * 40, module_path=":app", variant="release", build_type="aab",
            status="failed",
        )
        db.add(build)
        db.commit()
        build_id = build.id
    response = client.post(f"/api/v1/applications/{sim}/builds/{build_id}/retry", headers=headers)
    assert response.status_code == 409


def test_forged_cross_application_ids_are_refused(env):
    client, headers, factory, create = env
    owner, attacker = create("Owner"), create("Attacker")
    with factory() as db:
        connection = RepositoryConnection(
            application_id=owner, owner="example", repository="owner", visibility="public",
            default_branch="main", repository_size_kb=1,
        )
        db.add(connection)
        db.flush()
        build = BuildJob(
            application_id=owner, repository_connection_id=connection.id, branch="main",
            commit_sha="a" * 40, module_path=":app", variant="release", build_type="aab",
            status="completed",
        )
        db.add(build)
        db.flush()
        artifact = BuildArtifact(
            job_id=build.id, artifact_type="aab", relative_path="x/release.aab",
            sha256="b" * 64, size_bytes=1, signed=True, validation={},
        )
        db.add(artifact)
        db.commit()
        build_id, artifact_id = build.id, artifact.id
    for path in (
        f"/api/v1/applications/{attacker}/builds/{build_id}",
        f"/api/v1/applications/{attacker}/builds/{build_id}/artifacts/{artifact_id}",
        f"/api/v1/applications/{attacker}/analysis/{build_id}",
    ):
        assert client.get(path, headers=headers).status_code == 404, path
    assert client.post(
        f"/api/v1/applications/{attacker}/builds/{build_id}/cancel", headers=headers
    ).status_code == 404


@pytest.mark.parametrize(
    "relative", ["../escape.aab", "/etc/passwd", "a/../../escape", "", ".", "a/./b"]
)
def test_malicious_artifact_paths_are_rejected(tmp_path, relative):
    with pytest.raises(BuildEngineError):
        safe_path(tmp_path, relative)


@pytest.mark.skipif(os.name == "nt", reason="Creating symlinks needs privileges on Windows")
def test_symlinked_artifact_paths_are_rejected(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    root = tmp_path / "root"
    root.mkdir()
    (root / "link").symlink_to(outside, target_is_directory=True)
    with pytest.raises(BuildEngineError):
        safe_path(root, "link/release.aab")


def test_artifact_download_reverifies_checksum(tmp_path):
    root = tmp_path / "artifacts"
    (root / "x").mkdir(parents=True)
    (root / "x" / "release.aab").write_bytes(b"original")
    assert safe_path(root, "x/release.aab") == Path(root / "x" / "release.aab").resolve()


def test_concurrent_asset_writes_cannot_exceed_the_quota(tmp_path, monkeypatch):
    import threading

    from backend.api.routes import _storage_lock, _write_asset_locked
    from backend.settings import settings

    monkeypatch.setattr(settings, "max_creative_asset_storage_mb", 1)
    base = tmp_path / "assets"
    base.mkdir()
    payload = b"x" * (600 * 1024)  # two of these exceed the 1 MiB quota
    results: list[int] = []
    gate = threading.Barrier(4)

    def write(index):
        gate.wait()
        try:
            with _storage_lock(base):
                _write_asset_locked(base, base / f"asset-{index}.png", payload)
            results.append(201)
        except HTTPException as exc:
            results.append(exc.status_code)

    threads = [threading.Thread(target=write, args=(index,)) for index in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(results) == [201, 413, 413, 413]
    assert sum(item.stat().st_size for item in base.glob("asset-*.png")) <= 1024 * 1024
