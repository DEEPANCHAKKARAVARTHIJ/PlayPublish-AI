"""Opt-in, real GitHub-to-Docker APK/AAB acceptance test.

Requires public ANDROID_FIXTURE_REPOSITORY plus digest-pinned worker and validator images.
This test intentionally uses real GitHub, Git, Docker, Gradle, Android tooling and keytool.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.builds.images import is_immutable_image_reference
from backend.main import create_app
from backend.settings import settings

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_ANDROID_BUILD_INTEGRATION") != "1",
    reason="Set RUN_ANDROID_BUILD_INTEGRATION=1 with approved fixture and pinned tool images",
)


def _wait(client: TestClient, headers: dict[str, str], url: str, timeout: int = 3600) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        response = client.get(url, headers=headers)
        assert response.status_code == 200, response.text
        job = response.json()
        if job["status"] in {"completed", "failed", "cancelled"}:
            return job
        time.sleep(2)
    pytest.fail(f"Timed out waiting for job at {url}")


def test_real_public_android_repository_builds_validated_apk_and_aab(
    tmp_path: Path, monkeypatch
) -> None:
    fixture_url = os.environ["ANDROID_FIXTURE_REPOSITORY"]
    assert is_immutable_image_reference(settings.build_worker_image)
    assert is_immutable_image_reference(settings.build_validator_image)
    artifact_output = Path(os.environ.get("ANDROID_ACCEPTANCE_ARTIFACTS", tmp_path / "acceptance"))
    artifact_output.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("PLAYPUBLISH_SIGNING_TEST_STORE", secrets.token_urlsafe(24))
    monkeypatch.setenv("PLAYPUBLISH_SIGNING_TEST_KEY", secrets.token_urlsafe(24))
    monkeypatch.setattr(settings, "build_artifact_dir", str(tmp_path / "artifacts"))
    monkeypatch.setattr(settings, "signing_profile_dir", str(tmp_path / "signing"))
    # Acceptance-only wildcard binding (never allowed when APP_ENV=production).
    monkeypatch.setattr(
        settings,
        "signing_secret_bindings",
        '{"PLAYPUBLISH_SIGNING_TEST_STORE": ["*"], "PLAYPUBLISH_SIGNING_TEST_KEY": ["*"]}',
    )
    database = tmp_path / "acceptance.db"
    application = create_app(
        database_url=f"sqlite:///{database.as_posix()}",
        auth_username="acceptance",
        auth_password="acceptance-only-password",
        auth_secret="acceptance-test-secret-at-least-32-characters",
    )

    with TestClient(application) as client:
        token = client.post(
            "/api/v1/auth/token",
            json={"username": "acceptance", "password": "acceptance-only-password"},
        ).json()["access_token"]
        headers = {"Authorization": f"Bearer {token}"}
        created = client.post(
            "/api/v1/applications",
            headers=headers,
            json={"name": "Public Android fixture", "repository_url": fixture_url},
        )
        assert created.status_code == 201, created.text
        app_id = created.json()["id"]
        connected = client.post(
            f"/api/v1/applications/{app_id}/repository/validate", headers=headers
        )
        assert connected.status_code == 200, connected.text
        branches = client.get(
            f"/api/v1/applications/{app_id}/repository/branches", headers=headers
        ).json()
        branch = connected.json()["default_branch"]
        assert any(item["name"] == branch for item in branches)

        analysis = client.post(
            f"/api/v1/applications/{app_id}/analysis",
            headers=headers,
            json={"branch": branch, "commit_sha": os.environ["ANDROID_FIXTURE_COMMIT_SHA"]},
        )
        assert analysis.status_code == 202, analysis.text
        report_job = _wait(
            client, headers, f"/api/v1/applications/{app_id}/analysis/{analysis.json()['id']}"
        )
        assert report_job["status"] == "completed", report_job
        sha = report_job["commit_sha"]
        assert sha == os.environ["ANDROID_FIXTURE_COMMIT_SHA"]
        summary = report_job["report"]
        (artifact_output / "analysis-report.json").write_text(
            json.dumps({"commit_sha": sha, "report": summary}, indent=2), encoding="utf-8"
        )
        modules = [item for item in summary["modules"] if item.get("kind") == "application"]
        assert modules, "Fixture must contain a statically detected Android application module"
        module = modules[0]
        release = next(
            (item for item in module.get("variants", []) if item.lower().endswith("release")), None
        )
        assert release, "Fixture must expose a release variant"

        profile_response = client.post(
            f"/api/v1/applications/{app_id}/signing-profiles",
            headers=headers,
            json={
                "name": "Disposable CI test key",
                "key_alias": "fixture-upload",
                "store_password_env": "PLAYPUBLISH_SIGNING_TEST_STORE",
                "key_password_env": "PLAYPUBLISH_SIGNING_TEST_KEY",
                "test_only": True,
            },
        )
        assert profile_response.status_code == 201, profile_response.text
        profile_id = profile_response.json()["id"]
        approved = client.post(
            f"/api/v1/applications/{app_id}/signing-profiles/{profile_id}/approve-key-generation",
            headers=headers,
            json={"approved": True},
        )
        assert approved.status_code == 200
        profile = client.post(
            f"/api/v1/applications/{app_id}/signing-profiles/{profile_id}/generate",
            headers=headers,
        )
        assert profile.status_code == 200, profile.text
        fingerprint = profile.json()["certificate_sha256"]

        built = []
        for artifact_type, variant, signed in (
            ("apk", "debug", False),
            ("apk", release, True),
            ("aab", release, True),
        ):
            response = client.post(
                f"/api/v1/applications/{app_id}/builds",
                headers=headers,
                json={
                    "branch": branch,
                    "commit_sha": sha,
                    "module_path": module["path"],
                    "variant": variant,
                    "artifact_type": artifact_type,
                    "sign_release": signed,
                    "signing_profile_id": profile_id if signed else None,
                },
            )
            assert response.status_code == 202, response.text
            job = _wait(
                client, headers, f"/api/v1/applications/{app_id}/builds/{response.json()['id']}"
            )
            assert job["status"] == "completed", job
            assert job["commit_sha"] == sha
            artifact = job["artifacts"][0]
            assert artifact["validation"]["structural_validation"] == "passed"
            assert artifact["validation"]["sha256"] == artifact["sha256"]
            assert artifact["validation"]["build_variant"].casefold() == variant.casefold()
            assert artifact["validation"]["native_library_compatibility"] in {
                "passed",
                "no_native_libraries",
            }
            if artifact_type == "aab":
                assert artifact["validation"]["bundletool_validation"] == "passed"
            if signed:
                assert artifact["signed"] is True
                assert artifact["validation"]["signature_status"] == "signed"
                assert (
                    artifact["validation"]["certificate_sha256"].replace(":", "").lower()
                    == fingerprint
                )
                assert artifact["validation"]["publishing_eligibility"] == "ineligible"
            download = client.get(
                f"/api/v1/applications/{app_id}/builds/{job['id']}/artifacts/{artifact['id']}",
                headers=headers,
            )
            assert download.status_code == 200
            assert hashlib.sha256(download.content).hexdigest() == artifact["sha256"]
            artifact_name = f"{artifact_type}-{variant}.{artifact_type}"
            (artifact_output / artifact_name).write_bytes(download.content)
            (artifact_output / f"{artifact_type}-{variant}-validation.json").write_text(
                json.dumps(artifact["validation"], indent=2), encoding="utf-8"
            )
            built.append(job["id"])

        # Exercise queued cancellation and retry after completing real build executions.
        client.app.state.build_worker.stop()
        queued = client.post(
            f"/api/v1/applications/{app_id}/builds",
            headers=headers,
            json={
                "branch": branch,
                "commit_sha": sha,
                "module_path": module["path"],
                "variant": "debug",
                "artifact_type": "apk",
            },
        )
        assert queued.status_code == 202
        cancelled = client.post(
            f"/api/v1/applications/{app_id}/builds/{queued.json()['id']}/cancel", headers=headers
        )
        assert cancelled.status_code == 200 and cancelled.json()["status"] == "cancelled"
        retry = client.post(
            f"/api/v1/applications/{app_id}/builds/{queued.json()['id']}/retry", headers=headers
        )
        assert retry.status_code == 202
        assert (
            client.post(
                f"/api/v1/applications/{app_id}/builds/{retry.json()['id']}/cancel", headers=headers
            ).json()["status"]
            == "cancelled"
        )

    # Reopen the same database to verify durable reports, profile metadata and artifacts.
    reopened = create_app(
        database_url=f"sqlite:///{database.as_posix()}",
        auth_username="acceptance",
        auth_password="acceptance-only-password",
        auth_secret="acceptance-test-secret-at-least-32-characters",
        start_analysis_worker=False,
        start_build_worker=False,
    )
    with TestClient(reopened) as client:
        headers = {
            "Authorization": "Bearer "
            + client.post(
                "/api/v1/auth/token",
                json={"username": "acceptance", "password": "acceptance-only-password"},
            ).json()["access_token"]
        }
        history = client.get(f"/api/v1/applications/{app_id}/builds", headers=headers).json()
        assert all(job_id in {item["id"] for item in history} for job_id in built)
        (artifact_output / "build-history.json").write_text(
            json.dumps(history, indent=2), encoding="utf-8"
        )
        (artifact_output / "acceptance-result.json").write_text(
            json.dumps(
                {
                    "status": "passed",
                    "repository": fixture_url,
                    "commit_sha": sha,
                    "build_job_ids": built,
                    "artifact_sha256": {
                        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
                        for path in set(artifact_output.glob("*.apk"))
                        | set(artifact_output.glob("*.aab"))
                    },
                },
                indent=2,
            ),
            encoding="utf-8",
        )
