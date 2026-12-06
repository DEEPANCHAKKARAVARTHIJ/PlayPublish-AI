from concurrent.futures import ThreadPoolExecutor
from typing import ClassVar

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select

from backend.analyzer.android import _safe_path, analyze_android
from backend.database.models import (
    AnalysisJob,
    AnalysisReport,
    Application,
    EvidenceRecord,
    RepositoryConnection,
)
from backend.integrations.github import GitHubClient, GitHubError, Repository
from backend.main import create_app
from backend.workers.analysis import AnalysisWorker, process_queued_job

GROOVY = """plugins { id 'com.android.application' }
android {
    namespace 'com.example.runner'
    compileSdkVersion 35
    defaultConfig {
        applicationId 'com.example.runner'
        minSdkVersion 23
        targetSdkVersion 35
        versionCode 7
        versionName '2.1'
    }
    flavorDimensions 'distribution'
    productFlavors { create('free') }
}
dependencies { implementation 'com.google.android.gms:play-services-ads:23.0.0' }
"""
MANIFEST = """<manifest xmlns:android="http://schemas.android.com/apk/res/android" package="com.example.runner">
<uses-permission android:name="android.permission.INTERNET"/>
<application android:label="@string/app_name"/></manifest>"""


def test_groovy_multimodule_static_analysis_extracts_metadata_and_evidence():
    report = analyze_android(
        {
            "settings.gradle": "include ':app', ':engine'",
            "app/build.gradle": GROOVY,
            "engine/build.gradle": "plugins { id 'com.android.library' }",
            "app/src/main/AndroidManifest.xml": MANIFEST,
            "app/src/main/res/values/strings.xml": '<resources><string name="app_name">Runner</string></resources>',
            "app/src/main/java/Game.java": 'class Game { String endpoint = "https://api.example.test"; }',
        }
    )
    assert report["project_type"] == "android"
    assert report["summary"]["application_id"]["value"] == "com.example.runner"
    assert report["summary"]["application_name"]["value"] == "Runner"
    assert report["summary"]["version_code"]["value"] == "7"
    assert report["module_count"] == 2
    assert report["permissions"][0]["permission"] == "android.permission.INTERNET"
    assert any(item["category"] == "advertising" for item in report["dependencies"])
    assert all(
        finding["source_file"] and finding["evidence"] and finding["verification_status"]
        for finding in report["findings"]
    )


def test_kotlin_dsl_version_catalog_and_unknown_values_are_reported():
    report = analyze_android(
        {
            "settings.gradle.kts": 'include(":app", ":game")',
            "gradle/libs.versions.toml": '[libraries]\ncompose-ui = { module = "androidx.compose.ui:ui", version = "1.6.0" }\n',
            "app/build.gradle.kts": 'plugins { alias(libs.plugins.android.application) }\nandroid { namespace = "game.example" }\ndependencies { implementation(libs.compose.ui) }\n',
            "app/src/main/AndroidManifest.xml": '<manifest xmlns:android="http://schemas.android.com/apk/res/android"><application android:label="${appName}"/></manifest>',
            "app/src/main/kotlin/Main.kt": "@Composable fun Screen() = Unit",
        }
    )
    assert report["summary"]["application_id"]["value"] is None
    assert report["summary"]["application_id"]["verification_status"] == "unknown"
    assert any(item["category"] == "jetpack_compose" for item in report["dependencies"])


def test_non_android_repository_is_reported_without_guessing():
    report = analyze_android({"README.md": "A game."})
    assert report["project_type"] == "non_android_or_unresolved"
    assert report["summary"] == {}


def test_static_evidence_redacts_credential_values():
    report = analyze_android(
        {
            "app/build.gradle": 'android { versionName = "token=super-secret-value" }',
            "app/src/main/AndroidManifest.xml": '<manifest xmlns:android="http://schemas.android.com/apk/res/android"/>',
        }
    )
    serialized = str(report)
    assert "super-secret-value" not in serialized
    assert "[redacted]" in serialized


def test_repository_paths_reject_traversal():
    with pytest.raises(ValueError):
        _safe_path(__import__("pathlib").Path("C:/workspace"), "../../outside/build.gradle")
    with pytest.raises(ValueError):
        _safe_path(__import__("pathlib").Path("C:/workspace"), "CON/build.gradle")


def test_github_client_uses_fixed_host_disables_redirects_and_bounds_responses(monkeypatch):
    from backend.integrations import github

    calls = {}

    class Response:
        status_code = 200
        headers: ClassVar[dict[str, str]] = {}

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        @staticmethod
        def iter_bytes():
            yield b'{"ok": true}'

    class Client:
        def __init__(self, **kwargs):
            calls.update(kwargs)

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        @staticmethod
        def stream(method, path, params, headers):
            calls.update(method=method, path=path, params=params, headers=headers)
            return Response()

    monkeypatch.setattr(github.httpx, "Client", Client)
    assert GitHubClient("do-not-return-this-token")._get("/repos/owner/repo") == {"ok": True}
    assert calls["base_url"] == "https://api.github.com"
    assert calls["follow_redirects"] is False
    assert calls["trust_env"] is False
    assert calls["headers"]["Authorization"] == "Bearer do-not-return-this-token"
    assert "do-not-return-this-token" not in str({"ok": True})

    class LargeResponse(Response):
        @staticmethod
        def iter_bytes():
            yield b"123456"

    monkeypatch.setattr(Client, "stream", staticmethod(lambda *_args, **_kwargs: LargeResponse()))
    with pytest.raises(GitHubError, match="exceeds configured limits"):
        GitHubClient()._get("/repos/owner/repo", max_response_bytes=5)


class FakeGitHub:
    files: ClassVar[dict[str, bytes]] = {
        "settings": b'include(":app")',
        "gradle": b'plugins { id("com.android.application") }; android { namespace = "dev.demo"; compileSdk = 35; defaultConfig { applicationId = "dev.demo"; minSdk = 24; targetSdk = 35; versionCode = 2; versionName = "1.2" } }',
        "manifest": b'<manifest xmlns:android="http://schemas.android.com/apk/res/android"><uses-permission android:name="android.permission.INTERNET"/><application android:label="Demo"/></manifest>',
        "malicious": b'tasks.register("bad") { exec { commandLine "touch", "should-never-run" } }',
    }

    @staticmethod
    def from_url(_url):
        return "owner", "repo"

    @staticmethod
    def repository(owner, name):
        return Repository(owner, name, "private", "main", 12, f"{owner}/{name}")

    @staticmethod
    def branches(_owner, _repo):
        return [{"name": "main", "commit_sha": "a" * 40}]

    @staticmethod
    def commits(_owner, _repo, _branch):
        return [{"commit_sha": "a" * 40, "message": "Test commit", "date": "2026-01-01T00:00:00Z"}]

    @staticmethod
    def commit(_owner, _repo, ref):
        return "a" * 40 if ref in ("main", "a" * 40) else pytest.fail("Unexpected ref")

    @staticmethod
    def tree(_owner, _repo, _sha):
        return [
            {
                "path": "settings.gradle.kts",
                "type": "blob",
                "mode": "100644",
                "size": 20,
                "sha": "settings",
            },
            {
                "path": "app/build.gradle.kts",
                "type": "blob",
                "mode": "100644",
                "size": 200,
                "sha": "gradle",
            },
            {
                "path": "app/src/main/AndroidManifest.xml",
                "type": "blob",
                "mode": "100644",
                "size": 160,
                "sha": "manifest",
            },
            {
                "path": "app/malicious.gradle",
                "type": "blob",
                "mode": "100644",
                "size": 100,
                "sha": "malicious",
            },
            {
                "path": "../../escape.gradle",
                "type": "blob",
                "mode": "100644",
                "size": 10,
                "sha": "malicious",
            },
        ]

    def blob(self, _owner, _repo, sha):
        return self.files[sha]


def test_api_analysis_persists_actual_static_report_and_never_executes_repository(
    monkeypatch, tmp_path
):
    from backend.api import routes

    fake = FakeGitHub()
    monkeypatch.setattr(routes, "configured_client", lambda: fake)
    monkeypatch.setattr(
        routes.settings, "github_token", SecretStr("private-test-token-must-not-leak")
    )
    database = tmp_path / "phase2.sqlite3"
    app = create_app(
        database_url=f"sqlite:///{database.as_posix()}",
        auth_username="dev",
        auth_password="analysis-test-password",
        auth_secret="analysis-test-signing-secret-that-is-longer-than-32-bytes",
        start_analysis_worker=False,
    )
    marker = tmp_path / "should-never-run"
    before = marker.exists()
    with TestClient(app) as client:
        token = client.post(
            "/api/v1/auth/token", json={"username": "dev", "password": "analysis-test-password"}
        ).json()["access_token"]
        headers = {"Authorization": f"Bearer {token}"}
        app_id = client.post(
            "/api/v1/applications",
            headers=headers,
            json={"name": "Demo", "repository_url": "https://github.com/owner/repo"},
        ).json()["id"]
        connected = client.post(
            f"/api/v1/applications/{app_id}/repository/validate", headers=headers
        )
        assert connected.json()["visibility"] == "private"
        assert connected.json()["token_configured"] is True
        assert "private-test-token-must-not-leak" not in connected.text
        assert (
            client.get(
                f"/api/v1/applications/{app_id}/repository/branches", headers=headers
            ).json()[0]["name"]
            == "main"
        )
        assert (
            client.get(
                f"/api/v1/applications/{app_id}/repository/commits?branch=main", headers=headers
            ).json()["commits"][0]["commit_sha"]
            == "a" * 40
        )
        endpoint = f"/api/v1/applications/{app_id}/analysis"
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(
                pool.map(
                    lambda _: client.post(endpoint, headers=headers, json={"branch": "main"}),
                    range(2),
                )
            )
        assert [response.status_code for response in responses] == [202, 202]
        assert responses[0].json()["id"] == responses[1].json()["id"]
        job = responses[0].json()
        assert job["commit_sha"] == "a" * 40
        assert process_queued_job(app.state.session_factory, fake)
        result = client.get(
            f"/api/v1/applications/{app_id}/analysis/{job['id']}", headers=headers
        ).json()
        assert result["status"] == "completed"
        assert result["report"]["summary"]["application_id"]["value"] == "dev.demo"
        assert result["report"]["summary"]["application_name"]["value"] == "Demo"
        assert (
            client.get(f"/api/v1/applications/{app_id}/analysis", headers=headers).json()[0][
                "commit_sha"
            ]
            == "a" * 40
        )
        with app.state.session_factory() as db:
            report = db.scalar(select(AnalysisReport).where(AnalysisReport.commit_sha == "a" * 40))
            assert report is not None
            assert (
                db.scalar(select(EvidenceRecord).where(EvidenceRecord.report_id == report.id))
                is not None
            )
    assert marker.exists() == before
    restarted = create_app(
        database_url=f"sqlite:///{database.as_posix()}",
        auth_username="dev",
        auth_password="analysis-test-password",
        auth_secret="analysis-test-signing-secret-that-is-longer-than-32-bytes",
        start_analysis_worker=False,
    )
    with TestClient(restarted) as restarted_client:
        token = restarted_client.post(
            "/api/v1/auth/token",
            json={"username": "dev", "password": "analysis-test-password"},
        ).json()["access_token"]
        history = restarted_client.get(
            f"/api/v1/applications/{app_id}/analysis",
            headers={"Authorization": f"Bearer {token}"},
        ).json()
        assert history[0]["status"] == "completed"
        assert history[0]["report"]["summary"]["application_id"]["value"] == "dev.demo"


def test_worker_requeues_running_job_after_restart(monkeypatch, tmp_path):
    from backend.workers import analysis as worker_module

    app = create_app(
        database_url=f"sqlite:///{(tmp_path / 'recovery.sqlite3').as_posix()}",
        auth_username="dev",
        auth_password="analysis-test-password",
        auth_secret="analysis-test-signing-secret-that-is-longer-than-32-bytes",
        start_analysis_worker=False,
    )
    with TestClient(app):
        with app.state.session_factory() as db:
            application = Application(
                name="Recovery", repository_url="https://github.com/owner/repo"
            )
            db.add(application)
            db.flush()
            connection = RepositoryConnection(
                application_id=application.id,
                owner="owner",
                repository="repo",
                visibility="public",
                default_branch="main",
                repository_size_kb=1,
            )
            db.add(connection)
            db.flush()
            job = AnalysisJob(
                application_id=application.id,
                repository_connection_id=connection.id,
                branch="main",
                commit_sha="b" * 40,
                status="running",
                progress="Interrupted",
            )
            db.add(job)
            db.commit()
            job_id = job.id
        monkeypatch.setattr(worker_module, "process_queued_job", lambda _factory: False)
        worker = AnalysisWorker(app.state.session_factory)
        worker.start()
        with app.state.session_factory() as db:
            recovered = db.get(AnalysisJob, job_id)
            assert recovered.status == "queued"
            assert recovered.progress == "Recovered after server restart"
        worker.stop()
