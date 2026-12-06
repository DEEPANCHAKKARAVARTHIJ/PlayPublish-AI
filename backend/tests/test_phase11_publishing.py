"""Phase 11 Task 5: uncertain Google Play outcomes are never built upon or left wedged."""

from types import SimpleNamespace

from backend.database.models import (
    GooglePlayConnection,
    GooglePlayPackageLock,
    PlayConsolePackageLease,
    PlayEditSession,
    PublishingJob,
    ReleaseManifest,
)
from backend.publishing import mark_request_sent, request_was_sent
from backend.tests.test_console_safety import PACKAGE, env  # noqa: F401
from backend.workers.publishing import _block_edit_after_unknown


def _manifest(db, app_id):
    manifest = ReleaseManifest(
        application_id=app_id, artifact_id="a", analysis_report_id="a",
        listing_version_id="a", compliance_report_id="a", commit_sha="a" * 40,
        package_name=PACKAGE, version_code=2, version_name="1.0",
        artifact_sha256="b" * 64, certificate_sha256="c" * 64, track="internal",
        intended_status="draft", execution_mode="live", manifest={}, fingerprint="e" * 64,
    )
    db.add(manifest)
    db.flush()
    return manifest


def test_reconciling_an_uncertain_create_edit_frees_the_edit_slot(env):  # noqa: F811
    with env.factory() as db:
        manifest = _manifest(db, env.app_id)
        job = PublishingJob(
            application_id=env.app_id, manifest_id=manifest.id, mode="live",
            idempotency_key="create-x", operation="create_edit", state="unknown",
        )
        db.add(job)
        db.flush()
        db.add(GooglePlayConnection(application_id=env.app_id, mode="live",
                                    package_name=PACKAGE, active_edit_job_id=job.id))
        db.add(GooglePlayPackageLock(package_name=PACKAGE, credential_identity_hash="c" * 64,
                                     publishing_job_id=job.id, state="held"))
        db.add(PlayConsolePackageLease(package_name=PACKAGE, owner_kind="publishing",
                                       owner_id=job.id, state="held"))
        db.commit()
        manifest_id, job_id, fingerprint = manifest.id, job.id, manifest.fingerprint
    response = env.client.post(
        env.root + f"/google-play/manifests/{manifest_id}/manual-reconciliation",
        headers=env.headers,
        json={
            "publishing_job_id": job_id, "package_name": PACKAGE,
            "manifest_fingerprint": fingerprint, "observed_status": "no_change_confirmed",
            "evidence_note": "Verified in Play Console that no edit was created at all.",
            "developer_confirmed": True, "confirm_package_lock_release": True,
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["lock_released"] is True
    with env.factory() as db:
        assert db.query(GooglePlayConnection).one().active_edit_job_id is None
        assert db.get(PlayConsolePackageLease, PACKAGE).state == "released"


def test_unknown_mutation_blocks_the_edit_and_package(env):  # noqa: F811
    with env.factory() as db:
        manifest = _manifest(db, env.app_id)
        creator = PublishingJob(
            application_id=env.app_id, manifest_id=manifest.id, mode="live",
            idempotency_key="create-y", operation="create_edit", state="completed",
        )
        db.add(creator)
        db.flush()
        edit = PlayEditSession(
            application_id=env.app_id, job_id=creator.id, edit_id="edit-1", mode="live",
            package_name=PACKAGE, credential_identity_hash="c" * 64, state="validated",
            validated_fingerprint="f" * 64,
        )
        db.add(edit)
        db.flush()
        db.add(PlayConsolePackageLease(package_name=PACKAGE, owner_kind="publishing",
                                       owner_id=creator.id, state="held"))
        sync = PublishingJob(
            application_id=env.app_id, manifest_id=manifest.id, mode="live",
            idempotency_key="sync-y", operation="sync_listing", state="unknown",
            operation_payload={"edit_session_id": edit.id},
        )
        db.add(sync)
        db.flush()
        _block_edit_after_unknown(db, sync)
        db.commit()
        edit = db.get(PlayEditSession, edit.id)
        assert edit.state == "blocked" and edit.validated_fingerprint is None
        assert db.get(PlayConsolePackageLease, PACKAGE).state == "blocked"


def test_request_sent_marker_distinguishes_pre_request_failures():
    job = SimpleNamespace(id="job-1")
    assert request_was_sent(job.id) is False
    mark_request_sent(job.id)
    assert request_was_sent(job.id) is True
    assert request_was_sent(job.id) is False  # consumed


def test_images_upload_only_in_the_approved_manifest_order(env):  # noqa: F811
    import pytest
    from fastapi import HTTPException

    from backend.database.models import AssetVersion, ImageUploadRecord
    from backend.publishing import _require_upload_order

    with env.factory() as db:
        manifest = _manifest(db, env.app_id)
        shots = []
        for index in range(2):
            asset = AssetVersion(
                application_id=env.app_id, kind="phone-screenshot", relative_path=f"s{index}.png",
                sha256=f"{index:064x}", size_bytes=1,
            )
            db.add(asset)
            db.flush()
            shots.append(asset.id)
        manifest.creative_asset_ids = list(shots)
        creator = PublishingJob(
            application_id=env.app_id, manifest_id=manifest.id, mode="mock",
            idempotency_key="create-order", operation="create_edit", state="completed",
        )
        db.add(creator)
        db.flush()
        edit = PlayEditSession(
            application_id=env.app_id, job_id=creator.id, edit_id="edit-order", mode="mock",
            package_name=PACKAGE, credential_identity_hash="c" * 64, state="open",
        )
        db.add(edit)
        db.flush()
        with pytest.raises(HTTPException) as early:
            _require_upload_order(db, edit, manifest, {"asset_id": shots[1]})
        assert early.value.status_code == 409 and "order" in early.value.detail
        with pytest.raises(HTTPException):
            _require_upload_order(db, edit, manifest, {"asset_id": "not-in-manifest"})
        _require_upload_order(db, edit, manifest, {"asset_id": shots[0]})
        db.add(ImageUploadRecord(
            edit_session_id=edit.id, asset_version_id=shots[0], locale="en-US",
            image_type="phoneScreenshots", state="simulated",
        ))
        db.flush()
        _require_upload_order(db, edit, manifest, {"asset_id": shots[1]})
