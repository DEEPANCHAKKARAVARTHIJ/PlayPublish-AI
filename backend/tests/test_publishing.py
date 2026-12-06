import hashlib
import json
import shutil
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import select

from backend.compliance import _current_report_fingerprint
from backend.database.models import (
    AnalysisJob,
    AnalysisReport,
    Application,
    AssetApproval,
    AssetVersion,
    BuildArtifact,
    BuildJob,
    ComplianceApproval,
    ComplianceReport,
    DeveloperConfirmation,
    GameProfile,
    GooglePlayConnection,
    PrivacyPolicyVersion,
    RepositoryConnection,
    SigningProfile,
    StoreListingApproval,
    StoreListingDraft,
    StoreListingVersion,
)
from backend.google_play import (
    ANDROID_PUBLISHER_SCOPE,
    GooglePlayApiClient,
    GooglePlayError,
    MockGooglePlayClient,
    make_publisher,
)
from backend.main import create_app
from backend.settings import settings
from backend.workers.publishing import process_queued_job


@pytest.fixture
def publishing_client(tmp_path):
    app = create_app(
        database_url=f"sqlite:///{(tmp_path / 'publishing.db').as_posix()}",
        auth_username="developer",
        auth_password="test-only-password",
        auth_secret="test-only-publishing-secret-long-enough-001",
        start_analysis_worker=False,
    )
    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/token", json={"username": "developer", "password": "test-only-password"}
        )
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        created = client.post(
            "/api/v1/applications",
            headers=headers,
            json={"name": "Test Game", "repository_url": "https://github.com/example/game"},
        )
        assert created.status_code == 201
        application = created.json()
        with app.state.session_factory() as db:
            row = db.get(Application, application["id"])
            row.package_name = "com.example.game"
            db.commit()
        yield client, headers, application["id"]


def test_mock_connection_is_explicitly_simulated_without_external_calls(
    publishing_client, monkeypatch
):
    client, headers, application_id = publishing_client
    monkeypatch.setattr(settings, "google_play_mode", "mock")
    monkeypatch.setattr(
        GooglePlayApiClient,
        "_api",
        lambda self: pytest.fail("mock mode must not load Google credentials"),
    )
    path = f"/api/v1/applications/{application_id}/google-play/connection"
    configured = client.put(
        path, headers=headers, json={"package_name": "com.example.game", "mode": "mock"}
    )
    assert configured.status_code == 200, configured.text
    assert "token" not in configured.text.casefold()
    result = client.post(path + "/test", headers=headers, json={})
    assert result.status_code == 200, result.text
    assert result.json()["simulated"] is True
    assert result.json()["external_request_made"] is False


def test_dry_run_configuration_is_available_without_enabling_live_credentials(
    publishing_client, monkeypatch
):
    client, headers, application_id = publishing_client
    monkeypatch.setattr(settings, "google_play_mode", "mock")
    monkeypatch.setattr(
        GooglePlayApiClient,
        "_api",
        lambda self: pytest.fail("dry-run mode must not load Google credentials"),
    )
    path = f"/api/v1/applications/{application_id}/google-play/connection"
    configured = client.put(
        path, headers=headers, json={"package_name": "com.example.game", "mode": "dry_run"}
    )
    assert configured.status_code == 200, configured.text
    result = client.post(path + "/test", headers=headers, json={})
    assert result.status_code == 200
    assert result.json()["external_request_made"] is False
    assert result.json()["status"] == "prepared_locally"


def test_live_connection_requires_backend_mode_and_never_returns_credential_path(
    publishing_client, monkeypatch
):
    client, headers, application_id = publishing_client
    monkeypatch.setattr(settings, "google_play_mode", "mock")
    monkeypatch.setattr(
        settings, "google_play_credentials_file", "C:/private/google-service-account.json"
    )
    path = f"/api/v1/applications/{application_id}/google-play/connection"
    response = client.put(
        path,
        headers=headers,
        json={
            "package_name": "com.example.game",
            "mode": "live",
            "credential_reference": "service_account_file_env",
        },
    )
    assert response.status_code == 409
    assert "private" not in response.text


def test_connection_package_must_match_analysis_bound_application(publishing_client):
    client, headers, application_id = publishing_client
    path = f"/api/v1/applications/{application_id}/google-play/connection"
    response = client.put(
        path, headers=headers, json={"package_name": "com.other.game", "mode": "mock"}
    )
    assert response.status_code == 409


def test_connection_probe_refuses_to_create_competing_edit(publishing_client, monkeypatch):
    client, headers, application_id = publishing_client
    path = f"/api/v1/applications/{application_id}/google-play/connection"
    assert (
        client.put(
            path, headers=headers, json={"package_name": "com.example.game", "mode": "mock"}
        ).status_code
        == 200
    )
    with client.app.state.session_factory() as db:
        row = db.scalar(
            select(GooglePlayConnection).where(
                GooglePlayConnection.application_id == application_id
            )
        )
        row.active_edit_job_id = "existing-live-edit"
        db.commit()
    monkeypatch.setattr(
        "backend.publishing.make_publisher",
        lambda *args, **kwargs: pytest.fail("active edit must block probe"),
    )
    response = client.post(path + "/test", headers=headers, json={})
    assert response.status_code == 409


def test_nested_analysis_schema_and_sqlite_timestamps_are_normalized():
    from backend.publishing import _iso, _listed_field

    summary = {
        "report": {
            "summary": {
                "application_id": {"value": "com.example.game", "verification_status": "verified"},
                "version_code": {"value": "4", "verification_status": "verified"},
                "version_name": {"value": "2.0", "verification_status": "unknown"},
            }
        }
    }
    assert _listed_field(summary, "application_id") == "com.example.game"
    assert _listed_field(summary, "version_code") == "4"
    assert _listed_field(summary, "version_name") is None
    assert _iso(datetime(2026, 11, 30, 12, 30)).endswith("+00:00")


class _FakeRequest:
    def __init__(self, service, path, params):
        self.service, self.path, self.params = service, path, params

    def execute(self, num_retries=0):
        self.service.calls.append((self.path, self.params, num_retries))
        return self.service.responses.get(self.path, {})


class _FakeResource:
    def __init__(self, service, path=""):
        self.service, self.path = service, path

    def __getattr__(self, name):
        path = f"{self.path}.{name}" if self.path else name
        if name in {"applications", "edits", "tracks", "listings", "bundles", "images", "releases"}:
            return lambda: _FakeResource(self.service, path)
        return lambda **kwargs: _FakeRequest(self.service, path, kwargs)


class _FakeService(_FakeResource):
    def __init__(self, responses=None):
        self.calls = []
        self.responses = responses or {}
        super().__init__(self)


def test_google_publisher_uses_official_api_surface_through_fake_transport():
    transport = _FakeService(
        {
            "edits.insert": {"id": "edit-1"},
            "edits.tracks.list": {"tracks": [{"track": "internal"}]},
            "edits.commit": {"id": "edit-1"},
        }
    )
    client = GooglePlayApiClient("com.example.game")
    client._service = transport
    assert client.create_edit()["id"] == "edit-1"
    assert client.tracks("edit-1") == [{"track": "internal"}]
    client.commit_edit("edit-1", changes_not_sent_for_review=True)
    assert [call[0] for call in transport.calls] == [
        "edits.insert",
        "edits.tracks.list",
        "edits.commit",
    ]
    assert all(call[2] == 0 for call in transport.calls)
    assert transport.calls[-1][1]["changesNotSentForReview"] is True


def test_google_publisher_errors_are_sanitized_and_uncertain_commits_are_flagged():
    class ForbiddenRequest:
        def execute(self, **_kwargs):
            error = RuntimeError("token=service-secret")
            error.resp = type("Response", (), {"status": 403})()
            raise error

    client = GooglePlayApiClient("com.example.game")
    with pytest.raises(GooglePlayError) as denied:
        client._execute("track discovery", ForbiddenRequest())
    assert denied.value.code == "permission_denied"
    assert "service-secret" not in str(denied.value)

    class UnknownRequest:
        def execute(self, **_kwargs):
            raise TimeoutError("private response body")

    with pytest.raises(GooglePlayError) as unknown:
        client._execute("edit commit", UnknownRequest())
    assert unknown.value.outcome_unknown is True
    assert "private response body" not in str(unknown.value)


@pytest.mark.parametrize("operation", ["edit creation", "edit deletion", "edit commit"])
@pytest.mark.parametrize("status", [500, 502, 503])
def test_mutating_server_errors_are_uncertain_and_not_retried(operation, status):
    calls = []

    class ServerErrorRequest:
        def execute(self, **_kwargs):
            calls.append(1)
            error = RuntimeError("upstream response body contains private data")
            error.resp = type("Response", (), {"status": status})()
            raise error

    with pytest.raises(GooglePlayError) as uncertain:
        GooglePlayApiClient("com.example.game")._execute(operation, ServerErrorRequest())
    assert uncertain.value.outcome_unknown is True
    assert calls == [1]
    assert "private data" not in str(uncertain.value)


def test_local_live_guard_rejection_is_known_pre_request_failure():
    calls = []

    class NeverExecutedRequest:
        def execute(self, **_kwargs):
            calls.append(1)
            return {}

    def deny(_client):
        raise GooglePlayError("live_gate_disabled", "Live mode is disabled")

    with pytest.raises(GooglePlayError) as denied:
        GooglePlayApiClient("com.example.game", before_request=deny)._execute(
            "edit creation", NeverExecutedRequest()
        )
    assert denied.value.code == "live_gate_disabled"
    assert denied.value.outcome_unknown is False
    assert calls == []


def test_live_client_uses_google_application_default_credentials_without_network(monkeypatch):
    import google.auth
    import google_auth_httplib2
    import googleapiclient.discovery
    import httplib2

    from backend.settings import settings

    observed = {}
    monkeypatch.setattr(settings, "google_play_credentials_file", None)
    credentials = type(
        "Credentials", (), {"service_account_email": "publisher@example.iam.gserviceaccount.com"}
    )()
    monkeypatch.setattr(google.auth, "default", lambda *, scopes: (credentials, "fake-project"))
    monkeypatch.setattr(httplib2, "Http", lambda *, timeout: ("http", timeout))
    monkeypatch.setattr(
        google_auth_httplib2, "AuthorizedHttp", lambda credentials, *, http: (credentials, http)
    )

    def fake_build(api, version, *, http, cache_discovery):
        observed.update(api=api, version=version, http=http, cache_discovery=cache_discovery)
        return _FakeService()

    monkeypatch.setattr(googleapiclient.discovery, "build", fake_build)
    client = GooglePlayApiClient("com.example.game")
    client._api()
    assert observed["api"] == "androidpublisher"
    assert observed["version"] == "v3"
    assert observed["cache_discovery"] is False
    assert observed["http"][0] is credentials
    assert observed["http"][1] == ("http", settings.google_play_request_timeout_seconds)
    # The mock factory never constructs credentials or a Google API service.
    assert isinstance(make_publisher("mock", "com.example.game"), MockGooglePlayClient)
    assert ANDROID_PUBLISHER_SCOPE == "https://www.googleapis.com/auth/androidpublisher"


def test_google_credential_load_failures_do_not_disclose_backend_paths(monkeypatch):
    from backend.settings import settings

    protected_path = "C:/very-private/path/service-account.json"
    monkeypatch.setattr(settings, "google_play_credentials_file", protected_path)
    with pytest.raises(GooglePlayError) as error:
        GooglePlayApiClient("com.example.game")._api()
    assert error.value.code == "authentication"
    assert protected_path not in str(error.value)


@pytest.mark.parametrize("mode", ["mock", "live"])
def test_release_fixture_executes_and_audits_complete_lifecycle(
    publishing_client, tmp_path, monkeypatch, mode
):
    client, headers, application_id = publishing_client
    monkeypatch.setattr(settings, "google_play_mode", "live" if mode == "live" else "mock")
    monkeypatch.setattr(
        settings, "google_play_live_test_packages", "com.example.game" if mode == "live" else ""
    )
    artifact_root = Path(tempfile.gettempdir()) / f"pp-{application_id[:8]}"
    asset_root = Path(tempfile.gettempdir()) / f"ppa-{application_id[:8]}"
    monkeypatch.setattr(settings, "build_artifact_dir", str(artifact_root))
    monkeypatch.setattr(settings, "creative_asset_dir", str(asset_root))
    commit = "a" * 40
    certificate = "b" * 64
    with client.app.state.session_factory() as db:
        app = db.get(Application, application_id)
        repository = RepositoryConnection(
            application_id=app.id,
            owner="example",
            repository="game",
            visibility="public",
            default_branch="main",
            repository_size_kb=10,
        )
        db.add(repository)
        db.flush()
        profile = GameProfile(
            application_id=app.id, source_commit_sha=commit, analysis_report_id=None, facts={}
        )
        db.add(profile)
        db.flush()
        analysis_job = AnalysisJob(
            application_id=app.id,
            repository_connection_id=repository.id,
            branch="main",
            commit_sha=commit,
            attempt_index=1,
            status="completed",
        )
        db.add(analysis_job)
        db.flush()
        analysis = AnalysisReport(
            job_id=analysis_job.id,
            application_id=app.id,
            commit_sha=commit,
            analyzer_version="test",
            summary={
                "summary": {
                    "application_id": {
                        "value": "com.example.game",
                        "verification_status": "verified",
                    },
                    "version_code": {"value": "2", "verification_status": "verified"},
                    "version_name": {"value": "1.0", "verification_status": "verified"},
                }
            },
        )
        db.add(analysis)
        db.flush()
        profile.analysis_report_id = analysis.id
        signing = SigningProfile(
            application_id=app.id,
            name="test signer",
            key_alias="upload",
            store_password_env="STORE_PASS",
            key_password_env="KEY_PASS",
            expected_upload_certificate_sha256=certificate,
            test_only=False,
            production_approved_at=datetime.now(UTC),
            production_approved_by="developer",
        )
        db.add(signing)
        db.flush()
        build = BuildJob(
            application_id=app.id,
            repository_connection_id=repository.id,
            branch="main",
            commit_sha=commit,
            module_path=":app",
            variant="release",
            build_type="aab",
            sign_release=True,
            signing_profile_id=signing.id,
            status="completed",
            progress="Completed",
        )
        db.add(build)
        db.flush()
        artifact_bytes = b"simulated signed AAB fixture"
        digest = hashlib.sha256(artifact_bytes).hexdigest()
        relative = f"{app.id}/{build.id}/{digest}/release.aab"
        artifact_path = artifact_root / relative
        artifact_path.parent.mkdir(parents=True)
        artifact_path.write_bytes(artifact_bytes)
        artifact = BuildArtifact(
            job_id=build.id,
            artifact_type="aab",
            relative_path=relative,
            sha256=digest,
            size_bytes=len(artifact_bytes),
            signed=True,
            validation={
                "sha256": digest,
                "application_id": "com.example.game",
                "version_code": 2,
                "version_name": "1.0",
                "signature_status": "signed",
                "certificate_sha256": certificate,
                "structural_validation": "passed",
                "bundletool_validation": "passed",
                "native_library_compatibility": "no_native_libraries",
                "publishing_eligibility": "eligible",
            },
        )
        db.add(artifact)
        listing_draft = StoreListingDraft(
            application_id=app.id,
            profile_id=profile.id,
            source_commit_sha=commit,
            analysis_report_id=analysis.id,
            model="mock",
            prompt_version="1",
            status="approved",
        )
        db.add(listing_draft)
        db.flush()
        listing_content = {
            "title": "Game",
            "short_description": "A short description",
            "full_description": "A complete game description.",
        }
        canonical_listing = hashlib.sha256(
            json.dumps(
                listing_content, ensure_ascii=True, sort_keys=True, separators=(",", ":")
            ).encode()
        ).hexdigest()
        listing = StoreListingVersion(
            draft_id=listing_draft.id,
            version_number=1,
            locale="en-US",
            content=listing_content,
            application_id=app.id,
            source_commit_sha=commit,
            analysis_report_id=analysis.id,
            confirmed_facts_snapshot={},
            provider="mock",
            model="mock",
            prompt_version="1",
            content_sha256=canonical_listing,
            provenance_verified=True,
            approved_at=datetime.now(UTC),
            approved_by="developer",
        )
        db.add(listing)
        db.flush()
        db.add(
            StoreListingApproval(
                version_id=listing.id, approved_by="developer", content_sha256=canonical_listing
            )
        )
        # A second approved locale for the same commit: the manifest may not drop it silently.
        german = StoreListingVersion(
            draft_id=listing_draft.id, version_number=2, locale="de-DE", content=listing_content,
            application_id=app.id, source_commit_sha=commit, analysis_report_id=analysis.id,
            confirmed_facts_snapshot={}, provider="mock", model="mock", prompt_version="1",
            content_sha256=canonical_listing, provenance_verified=True,
            approved_at=datetime.now(UTC), approved_by="developer",
        )
        db.add(german)
        db.flush()
        db.add(
            StoreListingApproval(
                version_id=german.id, approved_by="developer", content_sha256=canonical_listing
            )
        )
        asset_path = asset_root / app.id / "icon.png"
        asset_path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGBA", (512, 512), (50, 120, 200, 255)).save(asset_path, format="PNG")
        asset_bytes = asset_path.read_bytes()
        asset_digest = hashlib.sha256(asset_bytes).hexdigest()
        asset = AssetVersion(
            application_id=app.id,
            kind="icon",
            relative_path=f"{app.id}/icon.png",
            sha256=asset_digest,
            size_bytes=len(asset_bytes),
            provenance={"origin": "fixture"},
            approved_sha256=asset_digest,
        )
        db.add(asset)
        db.flush()
        db.add(
            AssetApproval(asset_version_id=asset.id, approved_by="developer", sha256=asset_digest)
        )
        compliance = ComplianceReport(
            application_id=app.id,
            commit_sha=commit,
            build_artifact_sha256=digest,
            analysis_report_id=analysis.id,
            confirmed_facts_sha256="c" * 64,
            evidence_fingerprint="d" * 64,
            readiness="ready_for_submission_review",
            readiness_details={},
            created_by="developer",
        )
        db.add(compliance)
        db.flush()
        db.add(
            PrivacyPolicyVersion(
                report_id=compliance.id,
                version_number=1,
                content_markdown="Reviewed hosted policy",
                status="draft",
                updated_by="developer",
                payload={"status": "reviewed"},
            )
        )
        for key, value in (
            ("privacy_policy_url", "https://example.test/privacy"),
            ("privacy_policy_content_verified", True),
            ("privacy_policy_hosting_reviewed", True),
        ):
            db.add(
                DeveloperConfirmation(
                    report_id=compliance.id,
                    fact_key=key,
                    value={
                        "value": value,
                        "evidence": "Public HTTPS URL returned a bounded successful response; fixture owner confirmed content and hosting.",
                    },
                    confirmed_by="developer",
                )
            )
        db.flush()
        db.add(
            ComplianceApproval(
                report_id=compliance.id,
                evidence_fingerprint=_current_report_fingerprint(db, compliance),
                approved_by="developer",
            )
        )
        identity = hashlib.sha256(b"publisher@example.iam.gserviceaccount.com").hexdigest()
        db.add(
            GooglePlayConnection(
                application_id=app.id,
                package_name="com.example.game",
                mode=mode,
                credential_reference="application_default_credentials" if mode == "live" else None,
                status="verified" if mode == "live" else "simulated",
                credential_identity_hash=identity if mode == "live" else None,
                approved_credential_identity_hash=identity if mode == "live" else None,
                connection_approved_at=datetime.now(UTC) if mode == "live" else None,
                connection_approval_expires_at=(datetime.now(UTC) + timedelta(hours=1))
                if mode == "live"
                else None,
            )
        )
        db.commit()
        evidence_ids = {
            "artifact": artifact.id,
            "analysis": analysis.id,
            "listing": listing.id,
            "compliance": compliance.id,
        }

    if mode == "live":
        transport = _FakeService(
            {
                "edits.insert": {"id": "fake-live-edit-1"},
                "edits.tracks.list": {"tracks": [{"track": "internal", "releases": []}]},
                "edits.bundles.list": {"bundles": []},
                "edits.bundles.upload": {"versionCode": 2, "sha256": digest, "sha1": "c" * 40},
                "edits.listings.get": {
                    "language": "en-US",
                    "title": "Existing",
                    "shortDescription": "Old short",
                    "fullDescription": "Old full",
                },
                "edits.listings.patch": {
                    "language": "en-US",
                    "title": "Game",
                    "shortDescription": "A short description",
                    "fullDescription": "A complete game description.",
                },
                "edits.images.list": {"images": []},
                "edits.images.upload": {"id": "fake-image-1", "sha256": asset_digest},
                "edits.tracks.update": {
                    "track": "internal",
                    "releases": [{"versionCodes": [2], "status": "draft"}],
                },
                "edits.validate": {},
                "edits.commit": {"id": "fake-live-edit-1"},
                "applications.tracks.releases.list": {
                    "releases": [{"versionCodes": [2], "status": "draft"}]
                },
            }
        )

        def fake_publisher(
            selected_mode, package_name, *, credential_reference=None, before_request=None
        ):
            if selected_mode != "live":
                return make_publisher(
                    selected_mode, package_name, credential_reference=credential_reference
                )
            publisher = GooglePlayApiClient(
                package_name,
                credential_reference=credential_reference,
                before_request=before_request,
            )
            publisher._service = transport
            publisher._credential_identity_hash = identity
            return publisher

        monkeypatch.setattr("backend.publishing.make_publisher", fake_publisher)

    base = f"/api/v1/applications/{application_id}/google-play"
    manifest_request = {
        "artifact_id": evidence_ids["artifact"],
        "analysis_report_id": evidence_ids["analysis"],
        "listing_version_id": evidence_ids["listing"],
        "compliance_report_id": evidence_ids["compliance"],
        "creative_asset_ids": [asset.id],
        "track": "internal",
    }
    dropped = client.post(base + "/manifests", headers=headers, json=manifest_request)
    assert dropped.status_code == 409 and "de-DE" in dropped.json()["detail"]
    manifest_result = client.post(
        base + "/manifests",
        headers=headers,
        json={
            "artifact_id": evidence_ids["artifact"],
            "analysis_report_id": evidence_ids["analysis"],
            "listing_version_id": evidence_ids["listing"],
            "compliance_report_id": evidence_ids["compliance"],
            "creative_asset_ids": [asset.id],
            "excluded_listing_locales": ["de-DE"],
            "track": "internal",
            "release_notes": {"en-US": "Initial test"},
            "intended_status": "draft",
            "required_operations": ["upload_aab", "sync_listing", "upload_image", "update_track"],
        },
    )
    assert manifest_result.status_code == 201, manifest_result.text
    manifest_id = manifest_result.json()["id"]

    def approve(action, operation_payload, edit_session_id=None, confirm=False):
        preview = client.post(
            f"{base}/manifests/{manifest_id}/approval-preview",
            headers=headers,
            json={
                "action": action,
                "mode": mode,
                "operation_payload": operation_payload,
                "edit_session_id": edit_session_id,
                "confirm_no_unrelated_pending_changes": confirm,
            },
        )
        assert preview.status_code == 200, preview.text
        body = preview.json()
        response = client.post(
            f"{base}/manifests/{manifest_id}/approve",
            headers=headers,
            json={
                "action": action,
                "mode": mode,
                "operation_payload": operation_payload,
                "edit_session_id": edit_session_id,
                "external_change_preview": body["external_change_preview"],
                "fingerprint": body["fingerprint"],
                "acknowledge_action": True,
                "developer_authorized": True,
                "confirm_no_unrelated_pending_changes": confirm,
            },
        )
        assert response.status_code == 200, response.text

    approve("create_edit", {})
    prepared = client.post(
        f"{base}/manifests/{manifest_id}/jobs",
        headers={**headers, "Idempotency-Key": "lifecycle-job-001"},
        json={"mode": mode},
    )
    assert prepared.status_code == 201, prepared.text
    parent_job_id = prepared.json()["id"]

    def run(operation, operation_payload, key):
        queued = client.post(
            f"{base}/jobs/{parent_job_id}/operations",
            headers={**headers, "Idempotency-Key": key},
            json={"operation": operation, "payload": operation_payload},
        )
        assert queued.status_code == 202, queued.text
        if operation == "upload_aab":
            concurrent = client.post(
                f"{base}/jobs/{parent_job_id}/operations",
                headers={**headers, "Idempotency-Key": "concurrent-upload-001"},
                json={"operation": operation, "payload": operation_payload},
            )
            assert concurrent.status_code == 409
        assert process_queued_job(client.app.state.session_factory, worker_id="lifecycle-worker")
        result = client.get(f"{base}/jobs/{queued.json()['id']}", headers=headers)
        expected = "unknown" if operation == "reconcile" and mode == "live" else "completed"
        assert result.json()["state"] == expected, result.json()
        return result.json()

    create_result = run("create_edit", {}, "lifecycle-create-001")
    create_job_id = create_result["id"]
    edit_result = client.get(f"{base}/jobs/{create_job_id}/edit", headers=headers).json()["edit"]
    edit_id = edit_result["id"]
    upload_payload = {"edit_session_id": edit_id}
    approve("upload_aab", upload_payload, edit_id)
    run("upload_aab", upload_payload, "lifecycle-upload-001")

    listing_diff = client.post(
        f"{base}/jobs/{create_job_id}/listing-preview?locale=en-US", headers=headers, json={}
    )
    assert listing_diff.status_code == 200, listing_diff.text
    listing_payload = {"edit_session_id": edit_id, "preview_id": listing_diff.json()["id"]}
    approve("listing_update", listing_payload, edit_id)
    run("sync_listing", listing_payload, "lifecycle-listing-001")

    image_preview_response = client.post(
        f"{base}/jobs/{create_job_id}/image-preview",
        headers=headers,
        json={
            "edit_session_id": edit_id,
            "asset_id": asset.id,
            "locale": "en-US",
            "image_type": "icon",
            "ordering_index": 0,
        },
    )
    assert image_preview_response.status_code == 200, image_preview_response.text
    image_payload = {
        "edit_session_id": edit_id,
        "preview_id": image_preview_response.json()["id"],
        "asset_id": asset.id,
        "locale": "en-US",
        "image_type": "icon",
        "ordering_index": 0,
    }
    approve("image_upload", image_payload, edit_id)
    run("upload_image", image_payload, "lifecycle-image-001")

    track_payload = {"edit_session_id": edit_id, "track": "internal"}
    approve("track_update", track_payload, edit_id)
    run("update_track", track_payload, "lifecycle-track-001")
    validate_payload = {"edit_session_id": edit_id}
    approve("validate_edit", validate_payload, edit_id)
    run("validate_edit", validate_payload, "lifecycle-validate-001")
    # Approvals are single use: the same approval cannot authorize a second operation.
    reused = client.post(
        f"{base}/jobs/{parent_job_id}/operations",
        headers={**headers, "Idempotency-Key": "lifecycle-validate-002"},
        json={"operation": "validate_edit", "payload": validate_payload},
    )
    assert reused.status_code == 409 and "already used" in reused.json()["detail"]
    commit_payload = {"edit_session_id": edit_id, "confirm_no_unrelated_pending_changes": True}
    approve("commit_edit", commit_payload, edit_id, confirm=True)
    run("commit_edit", commit_payload, "lifecycle-commit-001")

    reconcile_payload = {"edit_session_id": edit_id}
    approve("reconcile", reconcile_payload, edit_id)
    run("reconcile", reconcile_payload, "lifecycle-reconcile-001")
    history = client.get(f"{base}/jobs/{create_job_id}/history", headers=headers)
    assert history.status_code == 200
    assert {row["operation"] for row in history.json()} >= {
        "create_edit",
        "upload_aab",
        "sync_listing",
        "update_track",
        "validate_edit",
        "commit_edit",
        "reconcile",
    }
    audit = client.get(base + "/audit", headers=headers)
    assert audit.status_code == 200
    assert "token" not in audit.text.casefold()
    assert create_result["state"] == "completed"
    if mode == "live":
        assert {call[0] for call in transport.calls} >= {
            "edits.insert",
            "edits.tracks.list",
            "edits.bundles.list",
            "edits.bundles.upload",
            "edits.images.list",
            "edits.images.upload",
            "edits.listings.get",
            "edits.listings.patch",
            "edits.tracks.update",
            "edits.validate",
            "edits.commit",
            "applications.tracks.releases.list",
        }
        commit_call = next(call for call in transport.calls if call[0] == "edits.commit")
        assert commit_call[1]["changesNotSentForReview"] is True
        assert commit_call[1]["changesInReviewBehavior"] == "ERROR_IF_IN_REVIEW"
    shutil.rmtree(artifact_root, ignore_errors=True)
    shutil.rmtree(asset_root, ignore_errors=True)
