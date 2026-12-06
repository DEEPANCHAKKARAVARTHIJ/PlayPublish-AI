import json
import zipfile
from datetime import UTC, datetime
from io import BytesIO

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy.exc import IntegrityError

from backend.api.routes import _persist_asset, _target_app_foreground
from backend.creative_assets import TEMPLATES, create_asset, encode_png, verify_asset
from backend.database.models import CaptureDeviceLease, CaptureJob, ReleaseManifest
from backend.main import create_app
from backend.settings import settings


@pytest.fixture
def asset_client(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "creative_asset_dir", str(tmp_path / "immutable-assets"))
    app = create_app(database_url=f"sqlite:///{(tmp_path / 'assets.db').as_posix()}",
        auth_username="developer", auth_password="test-only-password",
        auth_secret="test-only-asset-secret-that-is-long-enough-0001")
    with TestClient(app) as client:
        token = client.post("/api/v1/auth/token", json={"username": "developer", "password": "test-only-password"}).json()["access_token"]
        client.headers.update({"Authorization": f"Bearer {token}"})
        yield client


@pytest.mark.parametrize("template", sorted(TEMPLATES))
def test_deterministic_templates_meet_icon_and_feature_dimensions(template):
    icon = create_asset("icon", template, "Animal Sound Safari")
    graphic = create_asset("feature-graphic", template, "Animal Sound Safari")
    assert icon.size == (512, 512)
    assert verify_asset(encode_png(icon), "icon")["valid"]
    assert verify_asset(encode_png(graphic), "feature-graphic")["valid"]


def test_asset_generation_is_persistent_immutable_and_approved_by_checksum(asset_client):
    app = asset_client.post("/api/v1/applications", json={"name": "Safari", "repository_url": "https://github.com/example/safari"}).json()
    base = f"/api/v1/applications/{app['id']}/assets"
    generated = asset_client.post(base + "/generate", json={"kind": "icon", "template": "educational", "title": "Safari"})
    assert generated.status_code == 201, generated.text
    item = generated.json()
    assert item["provenance"]["origin"] == "deterministic-local-render"
    assert item["provenance"]["capture_type"] == "marketing-design-only"
    assert item["validation"]["valid"] is True
    approved = asset_client.post(base + f"/{item['id']}/approve")
    assert approved.status_code == 200 and approved.json()["approved"]
    downloaded = asset_client.get(base + f"/{item['id']}/download")
    assert downloaded.status_code == 200
    assert downloaded.headers["content-type"] == "image/png"
    assert asset_client.get(base).json()[0]["sha256"] == item["sha256"]
    assert asset_client.get(base + "/export").status_code == 422
    with asset_client.app.state.session_factory() as db:
        release = ReleaseManifest(application_id=app["id"], artifact_id="aab", analysis_report_id="analysis",
            listing_version_id="listing", compliance_report_id="compliance", commit_sha="a" * 40,
            package_name="com.example.safari", version_code=1, version_name="1.0", artifact_sha256="b" * 64,
            certificate_sha256="c" * 64, creative_asset_ids=[item["id"]], track="internal", release_notes={},
            intended_status="draft", manifest={}, fingerprint="d" * 64)
        db.add(release); db.commit(); release_id = release.id
    exported = asset_client.get(base + f"/export?manifest_id={release_id}")
    assert exported.status_code == 200
    with zipfile.ZipFile(BytesIO(exported.content)) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        assert manifest["release_manifest_id"] == release_id
        assert manifest["assets"][0]["sha256"] == item["sha256"]


def test_duplicate_asset_content_is_reported(asset_client):
    app = asset_client.post("/api/v1/applications", json={"name": "Safari", "repository_url": "https://github.com/example/safari"}).json()
    endpoint = f"/api/v1/applications/{app['id']}/assets/generate"
    payload = {"kind": "icon", "template": "educational", "title": "Safari"}
    assert asset_client.post(endpoint, json=payload).status_code == 201
    second = asset_client.post(endpoint, json=payload)
    assert second.status_code == 201
    assert any(item["code"] == "duplicate-content" for item in second.json()["findings"])


def test_identical_capture_bytes_keep_distinct_provenance(asset_client):
    app = asset_client.post("/api/v1/applications", json={"name": "Safari", "repository_url": "https://github.com/example/safari"}).json()
    data = encode_png(create_asset("phone-screenshot", "clean-gameplay-showcase", "Safari"))
    with asset_client.app.state.session_factory() as db:
        first = _persist_asset(db, app["id"], "actual-gameplay-capture", data,
            {"capture_id": "capture-a", "capture_type": "actual-device-screenshot"}, preserve_provenance=True)
        second = _persist_asset(db, app["id"], "actual-gameplay-capture", data,
            {"capture_id": "capture-b", "capture_type": "actual-device-screenshot"}, preserve_provenance=True)
        assert first["sha256"] == second["sha256"]
        assert first["id"] != second["id"]
        assert first["provenance"]["capture_id"] != second["provenance"]["capture_id"]
    derived = asset_client.post(f"/api/v1/applications/{app['id']}/assets/generate", json={
        "kind": "marketing-screenshot", "template": "clean-gameplay-showcase", "title": "Safari",
        "source_asset_id": first["id"],
    })
    assert derived.status_code == 201, derived.text
    assert derived.json()["provenance"]["source_provenance"]["capture_id"] == "capture-a"


def test_gameplay_capture_requires_target_app_foreground_verification():
    assert _target_app_foreground("topResumedActivity=ActivityRecord{abc com.example.game/.Main}", "com.example.game")
    assert not _target_app_foreground("topResumedActivity=ActivityRecord{abc com.other.app/.Main}", "com.example.game")
    assert not _target_app_foreground("mResumedActivity: unknown", "com.example.game")


def test_uploaded_source_is_not_labeled_as_gameplay_and_can_be_processed(asset_client):
    app = asset_client.post("/api/v1/applications", json={"name": "Safari", "repository_url": "https://github.com/example/safari"}).json()
    stream = BytesIO()
    Image.new("RGB", (320, 640), "orange").save(stream, format="PNG")
    source = asset_client.post(f"/api/v1/applications/{app['id']}/assets/source",
        files={"file": ("user-shot.png", stream.getvalue(), "image/png")})
    assert source.status_code == 201
    assert source.json()["provenance"]["origin"] == "user-upload"
    rendered = asset_client.post(f"/api/v1/applications/{app['id']}/assets/generate", json={
        "kind": "marketing-screenshot", "template": "puzzle", "source_asset_id": source.json()["id"], "caption": "Explore"})
    assert rendered.status_code == 201
    assert rendered.json()["provenance"]["capture_type"] == "marketing-design-only"


def test_reject_invalid_colors_and_unknown_templates():
    with pytest.raises(ValueError):
        create_asset("icon", "missing", "test")
    with pytest.raises(ValueError):
        create_asset("icon", "puzzle", "test", background="url(https://localhost)")


def test_screenshot_scenario_accepts_bounded_actions_and_rejects_shell_commands(asset_client):
    app = asset_client.post("/api/v1/applications", json={"name": "Safari", "repository_url": "https://github.com/example/safari"}).json()
    base = f"/api/v1/applications/{app['id']}/screenshot-scenarios"
    safe = asset_client.post(base, json={"name": "Main menu", "actions": [
        {"type": "launch"}, {"type": "wait", "seconds": 2},
        {"type": "tap", "x": 500, "y": 250}, {"type": "verify_screen", "text": "Play"},
        {"type": "capture"},
    ]})
    assert safe.status_code == 201
    assert safe.json()["actions"][2] == {"type": "tap", "x": 500, "y": 250}
    malicious = asset_client.post(base, json={"name": "Unsafe", "actions": [{"type": "shell", "command": "rm -rf /"}]})
    assert malicious.status_code == 422
    out_of_range = asset_client.post(base, json={"name": "Unsafe", "actions": [{"type": "tap", "x": 1001, "y": 0}]})
    assert out_of_range.status_code == 422


def test_asset_records_survive_server_restart(tmp_path, monkeypatch):
    database = f"sqlite:///{(tmp_path / 'restart-assets.db').as_posix()}"
    monkeypatch.setattr(settings, "creative_asset_dir", str(tmp_path / "restart-asset-files"))
    app = create_app(database_url=database, auth_username="developer", auth_password="test-only-password",
        auth_secret="test-only-asset-secret-that-is-long-enough-0001")
    with TestClient(app) as first:
        token = first.post("/api/v1/auth/token", json={"username": "developer", "password": "test-only-password"}).json()["access_token"]
        headers = {"Authorization": f"Bearer {token}"}
        created = first.post("/api/v1/applications", headers=headers,
            json={"name": "Safari", "repository_url": "https://github.com/example/safari"}).json()
        asset = first.post(f"/api/v1/applications/{created['id']}/assets/generate", headers=headers,
            json={"kind": "feature-graphic", "template": "puzzle", "title": "Safari"}).json()
    restarted = create_app(database_url=database, auth_username="developer", auth_password="test-only-password",
        auth_secret="test-only-asset-secret-that-is-long-enough-0001")
    with TestClient(restarted) as second:
        token = second.post("/api/v1/auth/token", json={"username": "developer", "password": "test-only-password"}).json()["access_token"]
        rows = second.get(f"/api/v1/applications/{created['id']}/assets", headers={"Authorization": f"Bearer {token}"}).json()
        assert rows[0]["sha256"] == asset["sha256"]
        assert rows[0]["integrity_valid"] is True


def test_capture_device_lease_prevents_concurrent_jobs_for_one_device(asset_client):
    app = asset_client.post("/api/v1/applications", json={"name": "Safari", "repository_url": "https://github.com/example/safari"}).json()
    expiry = datetime.now(UTC)
    with asset_client.app.state.session_factory() as db:
        first = CaptureJob(application_id=app["id"], artifact_sha256="a" * 64, source_commit_sha="b" * 40,
            device_profile={}, scenario_id="scenario-1", device_serial="emulator-5554")
        db.add(first); db.flush()
        db.add(CaptureDeviceLease(device_serial="emulator-5554", capture_job_id=first.id, lease_expires_at=expiry))
        db.commit()
        second = CaptureJob(application_id=app["id"], artifact_sha256="c" * 64, source_commit_sha="d" * 40,
            device_profile={}, scenario_id="scenario-2", device_serial="emulator-5554")
        db.add(second); db.flush()
        db.add(CaptureDeviceLease(device_serial="emulator-5554", capture_job_id=second.id, lease_expires_at=expiry))
        with pytest.raises(IntegrityError):
            db.commit()

