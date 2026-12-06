"""Approval-bound Google Play Publishing API v3 workflows."""

from __future__ import annotations

import hashlib
import json
import re
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.api.auth import current_user
from backend.builds.artifacts import belongs_to_build, sha256_file, verified_path
from backend.compliance import _current_report_fingerprint
from backend.creative_assets import verify_asset
from backend.database.db import get_db
from backend.database.models import (
    AnalysisReport,
    Application,
    AssetApproval,
    AssetValidationFinding,
    AssetVersion,
    BrowserPageEvidence,
    BrowserSession,
    BuildArtifact,
    BuildJob,
    BundleUploadRecord,
    ComplianceApproval,
    ComplianceReport,
    DeveloperConfirmation,
    ExternalOperationAttempt,
    GooglePlayConnection,
    GooglePlayPackageLock,
    ImageUploadRecord,
    ListingSyncRecord,
    PlayConsolePackageLease,
    PlayEditSession,
    PrivacyPolicyVersion,
    PublishingApproval,
    PublishingJob,
    ReconciliationRecord,
    ReleaseManifest,
    SanitizedAuditLog,
    SigningProfile,
    StoreListingApproval,
    StoreListingVersion,
    TrackSnapshot,
)
from backend.google_play import GooglePlayApiClient, GooglePlayError, make_publisher
from backend.package_identity import application_package
from backend.package_leases import acquire_package_lease, current_lease
from backend.security.secrets import contains_secret_material, redact_secrets
from backend.settings import settings

router = APIRouter()
TRACK_PUBLICATION_STATUSES = {"draft", "inProgress", "halted", "completed"}
IMAGE_TYPES = {
    "icon",
    "featureGraphic",
    "phoneScreenshots",
    "sevenInchScreenshots",
    "tenInchScreenshots",
    "tvScreenshots",
    "wearScreenshots",
}
APPROVAL_ACTIONS = {
    "create_edit",
    "validate_edit",
    "reconcile",
    "discover_tracks",
    "upload_aab",
    "listing_update",
    "image_upload",
    "track_update",
    "abandon_edit",
    "commit_edit",
    "production_rollout",
}
LIVE_MUTATIONS = {
    "create_edit",
    "upload_aab",
    "sync_listing",
    "upload_image",
    "update_track",
    "abandon_edit",
    "commit_edit",
    "production_rollout",
}
APPROVAL_FOR_OPERATION = {
    "sync_listing": "listing_update",
    "upload_image": "image_upload",
    "update_track": "track_update",
}


class ConnectionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    package_name: str = Field(
        min_length=3, max_length=255, pattern=r"^[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+$"
    )
    mode: str = Field(default="mock", pattern="^(mock|dry_run|live)$")
    credential_reference: str | None = Field(
        default=None, pattern="^(application_default_credentials|service_account_file_env)$"
    )


class ConnectionApprovalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    package_name: str = Field(min_length=3, max_length=255)
    authorize_connection_test: bool


class ManifestRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    artifact_id: str = Field(min_length=1, max_length=36)
    analysis_report_id: str = Field(min_length=1, max_length=36)
    listing_version_id: str = Field(min_length=1, max_length=36)
    # Additional approved localized listing versions (one per locale) for the same commit.
    additional_listing_version_ids: list[str] = Field(default_factory=list, max_length=20)
    # Approved locales for this commit that the developer deliberately leaves out. Any other
    # approved locale must be included, so none is dropped silently.
    excluded_listing_locales: list[str] = Field(default_factory=list, max_length=30)
    compliance_report_id: str = Field(min_length=1, max_length=36)
    creative_asset_ids: list[str] = Field(default_factory=list, max_length=30)
    track: str = Field(min_length=1, max_length=120)
    release_notes: dict[str, str] = Field(default_factory=dict, max_length=30)
    intended_status: str = Field(default="draft", pattern="^(draft|inProgress|completed)$")
    rollout_fraction: float | None = Field(default=None, ge=0.05, le=1.0)
    required_operations: list[str] = Field(
        default_factory=lambda: ["upload_aab", "sync_listing", "update_track"], max_length=10
    )


class ApprovalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: str = Field(min_length=3, max_length=64)
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    acknowledge_action: bool
    mode: str = Field(pattern="^(mock|dry_run|live)$")
    operation_payload: dict = Field(default_factory=dict, max_length=40)
    edit_session_id: str | None = Field(default=None, max_length=36)
    external_change_preview: dict = Field(default_factory=dict, max_length=40)
    developer_authorized: bool = False
    confirm_no_unrelated_pending_changes: bool = False


class ApprovalPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: str = Field(min_length=3, max_length=64)
    mode: str = Field(pattern="^(mock|dry_run|live)$")
    operation_payload: dict = Field(default_factory=dict, max_length=40)
    edit_session_id: str | None = Field(default=None, max_length=36)
    confirm_no_unrelated_pending_changes: bool = False


class ImagePreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    edit_session_id: str = Field(min_length=1, max_length=36)
    asset_id: str = Field(min_length=1, max_length=36)
    locale: str = Field(default="en-US", pattern=r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*$")
    image_type: str = Field(
        pattern=r"^(icon|featureGraphic|phoneScreenshots|sevenInchScreenshots|tenInchScreenshots|tvScreenshots|wearScreenshots)$"
    )
    ordering_index: int = Field(default=0, ge=0, le=100)


class JobRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: str = Field(pattern="^(mock|dry_run|live)$")


class OperationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation: str = Field(min_length=3, max_length=64)
    payload: dict = Field(default_factory=dict, max_length=40)


class ManualReconciliationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    publishing_job_id: str = Field(min_length=1, max_length=36)
    package_name: str = Field(min_length=3, max_length=255)
    manifest_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    observed_status: str = Field(pattern=r"^(release_present|no_change_confirmed|unresolved)$")
    observed_track: str | None = Field(default=None, max_length=80)
    observed_version_code: int | None = Field(default=None, ge=1)
    evidence_note: str = Field(min_length=20, max_length=2000)
    evidence_ids: list[str] = Field(default_factory=list, max_length=20)
    developer_confirmed: bool
    confirm_package_lock_release: bool


class ManualConnectionCleanupRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    package_name: str = Field(min_length=3, max_length=255)
    verified_no_open_edit: bool
    evidence_note: str = Field(min_length=20, max_length=2000)
    developer_confirmed: bool


def _application(db: Session, application_id: str) -> Application:
    row = db.get(Application, application_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Application not found")
    return row


def _connection(db: Session, application_id: str) -> GooglePlayConnection:
    row = db.scalar(
        select(GooglePlayConnection).where(GooglePlayConnection.application_id == application_id)
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Google Play connection is not configured")
    return row


def _manifest(db: Session, application_id: str, manifest_id: str) -> ReleaseManifest:
    row = db.scalar(
        select(ReleaseManifest).where(
            ReleaseManifest.application_id == application_id, ReleaseManifest.id == manifest_id
        )
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Release manifest not found")
    return row


def _job(db: Session, application_id: str, job_id: str) -> PublishingJob:
    row = db.scalar(
        select(PublishingJob).where(
            PublishingJob.application_id == application_id, PublishingJob.id == job_id
        )
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Publishing job not found")
    return row


def _canonical(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _iso(value: datetime | None) -> str | None:
    normalized = _utc(value)
    return normalized.isoformat() if normalized else None


def _approval_fingerprint(
    manifest: ReleaseManifest,
    action: str,
    *,
    mode: str | None = None,
    credential_identity_hash: str | None = None,
    operation_payload: dict | None = None,
    edit_session_id: str | None = None,
    preview: dict | None = None,
    developer_authorized: bool = False,
) -> str:
    return _canonical(
        {
            "manifest": manifest.fingerprint,
            "application": manifest.application_id,
            "action": action,
            "package": manifest.package_name,
            "mode": mode or manifest.execution_mode,
            "credential_identity_hash": credential_identity_hash,
            "payload_fingerprint": _canonical(operation_payload or {}),
            "track": manifest.track,
            "edit_session_id": edit_session_id,
            "preview_fingerprint": _canonical(preview or {}),
            "developer_authorized": bool(developer_authorized),
        }
    )


def _live_test_allowed(package_name: str) -> bool:
    allowed = {
        item.strip().casefold()
        for item in settings.google_play_live_test_packages.split(",")
        if item.strip()
    }
    return package_name.casefold() in allowed


def _validate_operation_payload(operation: str, payload: dict) -> dict:
    schemas = {
        "create_edit": set(),
        "validate_edit": {"edit_session_id"},
        "reconcile": {"edit_session_id"},
        "discover_tracks": {"edit_session_id"},
        "abandon_edit": {"edit_session_id"},
        "upload_aab": {"edit_session_id"},
        "sync_listing": {"edit_session_id", "preview_id"},
        "upload_image": {
            "edit_session_id",
            "preview_id",
            "asset_id",
            "locale",
            "image_type",
            "ordering_index",
        },
        "update_track": {"edit_session_id", "track"},
        "commit_edit": {"edit_session_id", "confirm_no_unrelated_pending_changes"},
    }
    allowed = schemas.get(operation)
    if allowed is None:
        raise HTTPException(status_code=422, detail="Unsupported Publishing API operation")
    if set(payload) - allowed:
        raise HTTPException(status_code=422, detail="Operation payload contains unsupported fields")
    if operation != "create_edit" and not isinstance(payload.get("edit_session_id"), str):
        raise HTTPException(status_code=422, detail="Operation requires an edit session ID")
    if operation == "sync_listing" and not isinstance(payload.get("preview_id"), str):
        raise HTTPException(
            status_code=422,
            detail="Listing synchronization requires a current before/after preview",
        )
    if operation == "upload_image" and not all(
        isinstance(payload.get(key), str)
        for key in ("preview_id", "asset_id", "locale", "image_type")
    ):
        raise HTTPException(
            status_code=422,
            detail="Image synchronization requires a complete approved image preview",
        )
    for key in ("asset_id", "preview_id", "track"):
        if key in payload and (
            not isinstance(payload[key], str) or not payload[key] or len(payload[key]) > 255
        ):
            raise HTTPException(status_code=422, detail=f"Operation field {key} is invalid")
    if "locale" in payload and not re.fullmatch(
        r"[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*", payload["locale"]
    ):
        raise HTTPException(status_code=422, detail="Operation locale is invalid")
    if "ordering_index" in payload and (
        not isinstance(payload["ordering_index"], int) or not 0 <= payload["ordering_index"] <= 100
    ):
        raise HTTPException(
            status_code=422, detail="Image ordering must be an integer from 0 to 100"
        )
    if (
        "confirm_no_unrelated_pending_changes" in payload
        and payload["confirm_no_unrelated_pending_changes"] is not True
    ):
        raise HTTPException(
            status_code=422,
            detail="Commit requires explicit owner confirmation that no unrelated pending changes will be submitted",
        )
    return payload


def _edit_expiry(data: dict) -> datetime | None:
    try:
        seconds = int(data.get("expiryTimeSeconds"))
        return datetime.fromtimestamp(seconds, UTC) if seconds > 0 else None
    except (TypeError, ValueError, OSError):
        return None


def _require_approval(
    db: Session,
    manifest: ReleaseManifest,
    action: str,
    *,
    mode: str,
    credential_identity_hash: str | None,
    operation_payload: dict | None = None,
    edit_session_id: str | None = None,
    preview: dict | None = None,
    developer_authorized: bool = True,
    job_id: str | None = None,
) -> PublishingApproval:
    expected = _approval_fingerprint(
        manifest,
        action,
        mode=mode,
        credential_identity_hash=credential_identity_hash,
        operation_payload=operation_payload,
        edit_session_id=edit_session_id,
        preview=preview,
        developer_authorized=developer_authorized,
    )
    row = db.scalar(
        select(PublishingApproval).where(
            PublishingApproval.manifest_id == manifest.id,
            PublishingApproval.action == action,
            PublishingApproval.fingerprint == expected,
        )
    )
    if (
        row is None
        or row.execution_mode != mode
        or row.credential_identity_hash != credential_identity_hash
        or row.operation_payload_fingerprint != _canonical(operation_payload or {})
        or row.destination_track != manifest.track
        or row.edit_session_id != edit_session_id
        or row.preview_fingerprint != _canonical(preview or {})
        or not row.developer_authorized
        or (_utc(row.expires_at) is not None and _utc(row.expires_at) <= datetime.now(UTC))
        # At execution the approval must be the one this job consumed when it was enqueued.
        or (job_id is not None and row.consumed_by_job_id != job_id)
    ):
        raise HTTPException(
            status_code=409,
            detail=f"Fresh operation-specific approval for {action} is required for this mode, credential, package, payload, edit and destination",
        )
    return row


def _approval_preview(
    db: Session,
    manifest: ReleaseManifest,
    action: str,
    mode: str,
    operation_payload: dict,
    edit_session_id: str | None,
    identity: str | None,
    confirm_no_unrelated_pending_changes: bool,
) -> dict:
    if action == "commit_edit" and mode == "live" and not confirm_no_unrelated_pending_changes:
        raise HTTPException(
            status_code=422,
            detail="Commit preview requires explicit owner confirmation about unrelated pending Console changes",
        )
    preview = {
        "action": action,
        "mode": mode,
        "application_id": manifest.application_id,
        "package_name": manifest.package_name,
        "manifest_fingerprint": manifest.fingerprint,
        "track": manifest.track,
        "version_code": manifest.version_code,
        "version_name": manifest.version_name,
        "edit_session_id": edit_session_id,
        "credential_identity_authorized": bool(identity),
        "payload": operation_payload,
        "commit_will_submit_for_review": False,
        "unrelated_console_changes_confirmation": bool(confirm_no_unrelated_pending_changes),
    }
    if action == "listing_update":
        row = db.get(ListingSyncRecord, operation_payload.get("preview_id"))
        if (
            not row
            or row.edit_session_id != edit_session_id
            or row.listing_version_id not in _manifest_listing_ids(manifest)
        ):
            raise HTTPException(
                status_code=409, detail="A matching exact before/after listing preview is required"
            )
        preview["before"] = row.before_snapshot
        preview["after"] = row.after_snapshot
        preview["locale"] = row.locale
    elif action == "track_update":
        # The newest snapshot, exactly as the executor selects it. Its id is part of the
        # approved preview, so a newer observation after approval invalidates the approval.
        snapshot = db.scalar(
            select(TrackSnapshot)
            .where(
                TrackSnapshot.edit_session_id == edit_session_id,
                TrackSnapshot.track_id == operation_payload.get("track"),
            )
            .order_by(TrackSnapshot.observed_at.desc(), TrackSnapshot.id.desc())
            .limit(1)
        )
        if not snapshot:
            raise HTTPException(
                status_code=409,
                detail="Track update requires a current snapshot of the exact existing track",
            )
        before = snapshot.payload
        old_releases = list(before.get("releases") or [])
        new_release = {
            "name": f"PlayPublish {manifest.version_name}",
            "versionCodes": [manifest.version_code],
            "status": manifest.intended_status,
            "releaseNotes": [
                {"language": locale, "text": note}
                for locale, note in manifest.release_notes.items()
            ],
        }
        if manifest.manifest.get("rollout_fraction") is not None:
            new_release["userFraction"] = manifest.manifest["rollout_fraction"]
        preview["before"] = before
        preview["snapshot_id"] = snapshot.id
        preview["after"] = {
            "track": manifest.track,
            "releases": old_releases + [new_release],
            "preservation": "Existing releases retained; new release appended.",
        }
    elif action == "upload_image":
        asset = db.get(AssetVersion, operation_payload.get("asset_id"))
        image_preview = db.get(ImageUploadRecord, operation_payload.get("preview_id"))
        if (
            not asset
            or not image_preview
            or image_preview.state != "preview"
            or image_preview.edit_session_id != edit_session_id
            or image_preview.asset_version_id != asset.id
            or image_preview.locale != operation_payload.get("locale")
            or image_preview.image_type != operation_payload.get("image_type")
            or image_preview.ordering_index != operation_payload.get("ordering_index")
        ):
            raise HTTPException(
                status_code=409,
                detail="A current image order and synchronization preview is required",
            )
        preview["before"] = image_preview.before_snapshot
        preview["after"] = image_preview.after_snapshot
        preview["preservation"] = (
            "Existing images are preserved; this workflow adds images and never deletes them."
        )
    elif action == "upload_aab":
        preview["before"] = {"version_code": "queried within the edit immediately before upload"}
        preview["after"] = {
            "version_code": manifest.version_code,
            "artifact_sha256": manifest.artifact_sha256,
        }
    elif action == "commit_edit":
        edit = db.get(PlayEditSession, edit_session_id) if edit_session_id else None
        if (
            not edit
            or edit.state != "validated"
            or not edit.validated_fingerprint
            or edit.validated_fingerprint != _edit_content_fingerprint(db, edit)
        ):
            raise HTTPException(
                status_code=409,
                detail="Commit approval is available only after Google validates the exact current edit contents",
            )
        preview["validated_edit_fingerprint"] = edit.validated_fingerprint
        preview["external_side_effect_warning"] = (
            "Google documents that committing may send unrelated Console changes already ready for review. Owner confirmation is required."
        )
    if action == "commit_edit":
        preview["commit_semantics"] = (
            "Commit with changesNotSentForReview and ERROR_IF_IN_REVIEW; review submission remains a manual Console step."
        )
    if action == "send_for_review":
        raise HTTPException(
            status_code=422,
            detail="Sending changes for review is a separate manual Google Play Console action",
        )
    return preview


def _approval_identity(db: Session, manifest: ReleaseManifest, mode: str) -> str | None:
    if mode != manifest.execution_mode:
        raise HTTPException(
            status_code=409,
            detail="A manifest prepared in another execution mode cannot authorize this operation",
        )
    if mode != "live":
        return None
    connection = _connection(db, manifest.application_id)
    approved_until = _utc(connection.connection_approval_expires_at)
    if (
        settings.google_play_mode != "live"
        or connection.mode != "live"
        or connection.status != "verified"
        or not _live_test_allowed(manifest.package_name)
        or connection.package_name != manifest.package_name
        or not connection.credential_identity_hash
        or connection.approved_credential_identity_hash != connection.credential_identity_hash
        or not approved_until
        or approved_until <= datetime.now(UTC)
    ):
        raise HTTPException(
            status_code=409,
            detail="Live connection, package allowlist, credential principal or connection approval is not current",
        )
    return connection.credential_identity_hash


def _fresh_manifest(db: Session, manifest: ReleaseManifest, mode: str) -> dict:
    app = _application(db, manifest.application_id)
    request = ManifestRequest(
        artifact_id=manifest.artifact_id,
        analysis_report_id=manifest.analysis_report_id,
        listing_version_id=manifest.listing_version_id,
        additional_listing_version_ids=_additional_listing_ids(manifest),
        excluded_listing_locales=list((manifest.manifest or {}).get("excluded_listing_locales", [])),
        compliance_report_id=manifest.compliance_report_id,
        creative_asset_ids=list(manifest.creative_asset_ids or []),
        track=manifest.track,
        release_notes=dict(manifest.release_notes or {}),
        intended_status=manifest.intended_status,
        rollout_fraction=(manifest.manifest or {}).get("rollout_fraction"),
        required_operations=list(manifest.required_operations or []),
    )
    current, _assets = _manifest_ready(db, app, request, mode)
    identity = None
    if mode == "live":
        connection = _connection(db, manifest.application_id)
        identity = connection.credential_identity_hash
    current["credential_identity_hash"] = identity
    current["rollout_fraction"] = request.rollout_fraction
    if _canonical(current) != _canonical(manifest.manifest):
        raise HTTPException(
            status_code=409,
            detail="Release evidence changed after manifest creation; prepare and approve a new manifest",
        )
    return current


def _edit_content_fingerprint(db: Session, edit: PlayEditSession) -> str:
    rows = []
    for attempt in db.scalars(
        select(ExternalOperationAttempt)
        .where(ExternalOperationAttempt.application_id == edit.application_id)
        .order_by(ExternalOperationAttempt.created_at)
    ):
        operation_job = db.get(PublishingJob, attempt.job_id)
        if (
            not operation_job
            or operation_job.manifest_id != db.get(PublishingJob, edit.job_id).manifest_id
        ):
            continue
        payload = operation_job.operation_payload or {}
        if payload.get("edit_session_id") != edit.id or operation_job.operation in {
            "validate_edit",
            "reconcile",
            "discover_tracks",
        }:
            continue
        if (
            attempt.state != "completed"
            if edit.mode == "live"
            else attempt.state not in {"completed", "simulated"}
        ):
            continue
        rows.append(
            {
                "operation": attempt.operation,
                "request": attempt.request_fingerprint,
                "response": attempt.response_summary,
            }
        )
    return _canonical(
        {
            "manifest": db.get(
                ReleaseManifest, db.get(PublishingJob, edit.job_id).manifest_id
            ).fingerprint,
            "edit_id": edit.edit_id,
            "operations": rows,
        }
    )


def _release_package_lock(db: Session, job_id: str, *, blocked: bool = False) -> None:
    lock = db.scalar(
        select(GooglePlayPackageLock).where(GooglePlayPackageLock.publishing_job_id == job_id)
    )
    if lock:
        lock.state = "blocked" if blocked else "released"
    shared = db.scalar(
        select(PlayConsolePackageLease).where(
            PlayConsolePackageLease.owner_kind == "publishing",
            PlayConsolePackageLease.owner_id == job_id,
        )
    )
    if shared:
        shared.state = "blocked" if blocked else "released"


EDIT_TERMINAL_OPERATIONS = frozenset({"create_edit", "commit_edit", "reconcile", "abandon_edit"})


def _restore_held_package_lock(db: Session, owner_job_id: str) -> None:
    lock = db.scalar(
        select(GooglePlayPackageLock).where(GooglePlayPackageLock.publishing_job_id == owner_job_id)
    )
    if lock:
        lock.state = "held"
    shared = db.scalar(
        select(PlayConsolePackageLease).where(
            PlayConsolePackageLease.owner_kind == "publishing",
            PlayConsolePackageLease.owner_id == owner_job_id,
        )
    )
    if shared:
        shared.state = "held"


def _edit_for_job(db: Session, job: PublishingJob) -> PlayEditSession | None:
    edit = db.scalar(select(PlayEditSession).where(PlayEditSession.job_id == job.id))
    if edit is None and isinstance((job.operation_payload or {}).get("edit_session_id"), str):
        edit = db.get(PlayEditSession, job.operation_payload["edit_session_id"])
        if edit and edit.application_id != job.application_id:
            edit = None
    return edit


def _edit_has_other_uncertain_job(
    db: Session, edit: PlayEditSession, job: PublishingJob
) -> bool:
    """Any other operation on the same edit whose external outcome is still unknown."""
    for other in db.scalars(
        select(PublishingJob).where(
            PublishingJob.application_id == job.application_id,
            PublishingJob.manifest_id == job.manifest_id,
            PublishingJob.id != job.id,
            PublishingJob.state.in_(("unknown", "blocked")),
        )
    ):
        if other.id == edit.job_id or (other.operation_payload or {}).get(
            "edit_session_id"
        ) == edit.id:
            return True
    return False


def _completed_edit_operations(db: Session, edit: PlayEditSession) -> set[str]:
    completed: set[str] = set()
    for attempt in db.scalars(
        select(ExternalOperationAttempt)
        .where(ExternalOperationAttempt.application_id == edit.application_id)
        .order_by(ExternalOperationAttempt.created_at)
    ):
        operation_job = db.get(PublishingJob, attempt.job_id)
        if (
            operation_job
            and (operation_job.operation_payload or {}).get("edit_session_id") == edit.id
            and (
                attempt.state == "completed"
                if edit.mode == "live"
                else attempt.state in {"completed", "simulated"}
            )
        ):
            completed.add(operation_job.operation)
    return completed


def _asset_file_valid(asset: AssetVersion) -> bool:
    """Containment, symlink and streamed checksum checks shared with asset downloads."""
    from backend.api.routes import _asset_path

    try:
        path = _asset_path(asset)
    except (HTTPException, RuntimeError):
        return False
    return path.is_file() and sha256_file(path) == asset.sha256


def _require_upload_order(
    db: Session, edit: PlayEditSession, manifest: ReleaseManifest, operation_payload: dict
) -> None:
    """Images of one kind are uploaded in the manifest's approved order: every earlier
    asset of the same kind must already be uploaded to this edit."""
    asset_id = operation_payload.get("asset_id")
    order = list(manifest.creative_asset_ids or [])
    if asset_id not in order:
        raise HTTPException(status_code=409, detail="The image is not part of this release manifest")
    asset = db.get(AssetVersion, asset_id)
    uploaded = {
        row.asset_version_id
        for row in db.scalars(
            select(ImageUploadRecord).where(
                ImageUploadRecord.edit_session_id == edit.id,
                ImageUploadRecord.state.in_(
                    {"uploaded"} if edit.mode == "live" else {"uploaded", "simulated"}
                ),
            )
        )
    }
    earlier = order[: order.index(asset_id)]
    kinds = {
        row.id: row.kind
        for row in db.scalars(select(AssetVersion).where(AssetVersion.id.in_(earlier)))
    } if earlier else {}
    pending = [item for item in earlier if kinds.get(item) == asset.kind and item not in uploaded]
    if pending:
        raise HTTPException(
            status_code=409,
            detail="Upload images in the approved manifest order; earlier "
            f"{asset.kind} assets are not uploaded yet",
        )


def _require_state_predecessors(
    db: Session,
    operation: str,
    edit: PlayEditSession,
    manifest: ReleaseManifest,
    operation_payload: dict | None = None,
) -> None:
    completed = _completed_edit_operations(db, edit)
    required = set(manifest.required_operations or [])
    if edit.state not in {"open", "validated"} and operation not in {"reconcile", "abandon_edit"}:
        raise HTTPException(
            status_code=409, detail="This edit is not open for the requested operation"
        )
    if operation == "upload_image" and operation_payload is not None:
        _require_upload_order(db, edit, manifest, operation_payload)
    if operation in {"sync_listing", "upload_image", "update_track"}:
        if "upload_aab" not in completed:
            raise HTTPException(
                status_code=409,
                detail="Listing, image and track changes require a completed bundle upload first",
            )
        if (
            operation in {"upload_image", "update_track"}
            and "sync_listing" in required
            and "sync_listing" not in completed
        ):
            raise HTTPException(
                status_code=409,
                detail="Complete all required listing synchronizations before assets or track assignment",
            )
    if operation == "validate_edit":
        missing = required - completed
        listing_locales = set((manifest.manifest or {}).get("required_listing_locales", []))
        synced_locales = {
            row.locale
            for row in db.scalars(
                select(ListingSyncRecord).where(
                    ListingSyncRecord.edit_session_id == edit.id,
                    ListingSyncRecord.state.in_(
                        {"applied"} if edit.mode == "live" else {"applied", "simulated"}
                    ),
                )
            )
        }
        if "sync_listing" in required and not listing_locales.issubset(synced_locales):
            missing.add(
                "sync_listing locales: " + ", ".join(sorted(listing_locales - synced_locales))
            )
        if "upload_image" in required:
            uploaded_assets = {
                row.asset_version_id
                for row in db.scalars(
                    select(ImageUploadRecord).where(
                        ImageUploadRecord.edit_session_id == edit.id,
                        ImageUploadRecord.state.in_(
                            {"uploaded"} if edit.mode == "live" else {"uploaded", "simulated"}
                        ),
                    )
                )
            }
            missing_assets = set(manifest.creative_asset_ids or []) - uploaded_assets
            if missing_assets:
                missing.add("upload_image assets: " + ", ".join(sorted(missing_assets)))
        if missing:
            raise HTTPException(
                status_code=409,
                detail="Edit validation is blocked; required operations are incomplete: "
                + ", ".join(sorted(missing)),
            )
    if operation == "commit_edit":
        current = _edit_content_fingerprint(db, edit)
        if not edit.validated_fingerprint or edit.validated_fingerprint != current:
            raise HTTPException(
                status_code=409,
                detail="Commit requires Google validation of the exact current edit contents",
            )
        missing = required - completed
        if "sync_listing" in required:
            listing_locales = set((manifest.manifest or {}).get("required_listing_locales", []))
            synced_locales = {
                row.locale
                for row in db.scalars(
                    select(ListingSyncRecord).where(
                        ListingSyncRecord.edit_session_id == edit.id,
                        ListingSyncRecord.state.in_(
                            {"applied"} if edit.mode == "live" else {"applied", "simulated"}
                        ),
                    )
                )
            }
            if not listing_locales.issubset(synced_locales):
                missing.add(
                    "sync_listing locales: " + ", ".join(sorted(listing_locales - synced_locales))
                )
        if "upload_image" in required:
            uploaded_assets = {
                row.asset_version_id
                for row in db.scalars(
                    select(ImageUploadRecord).where(
                        ImageUploadRecord.edit_session_id == edit.id,
                        ImageUploadRecord.state.in_(
                            {"uploaded"} if edit.mode == "live" else {"uploaded", "simulated"}
                        ),
                    )
                )
            }
            missing_assets = set(manifest.creative_asset_ids or []) - uploaded_assets
            if missing_assets:
                missing.add("upload_image assets: " + ", ".join(sorted(missing_assets)))
        if missing:
            raise HTTPException(
                status_code=409,
                detail="Commit is blocked; required manifest operations are incomplete: "
                + ", ".join(sorted(missing)),
            )


def _safe_external(value):
    if isinstance(value, dict):
        return {
            str(key)[:100]: _safe_external(item)
            for key, item in value.items()
            if str(key).casefold()
            not in {"token", "access_token", "refresh_token", "private_key", "client_secret"}
        }
    if isinstance(value, list):
        return [_safe_external(item) for item in value[:200]]
    if isinstance(value, str):
        return redact_secrets(value, limit=4000)
    return value


def _listed_field(summary: dict, field: str) -> object:
    # AnalysisReport.summary stores the complete analyzer envelope:
    # {"summary": {field: {"value": ..., "verification_status": ...}}}.
    if isinstance(summary.get("report"), dict):
        summary = summary["report"]
    if isinstance(summary.get("summary"), dict):
        summary = summary["summary"]
    value = summary.get(field)
    if isinstance(value, dict):
        if "value" not in value or value.get("verification_status") != "verified":
            return None
        return value.get("value")
    return None


def _manifest_listing_ids(manifest: ReleaseManifest) -> set[str]:
    ids = {item["id"] for item in (manifest.manifest or {}).get("listing_versions", [])}
    return ids | {manifest.listing_version_id}


def _additional_listing_ids(manifest: ReleaseManifest) -> list[str]:
    return sorted(_manifest_listing_ids(manifest) - {manifest.listing_version_id})


def _approved_localized_listings(
    db: Session, app: Application, primary: StoreListingVersion, payload: ManifestRequest
) -> list[StoreListingVersion]:
    """Validate extra localized versions with the same gates as the primary listing."""
    locales = {primary.locale}
    selected = []
    for version_id in payload.additional_listing_version_ids:
        version = db.get(StoreListingVersion, version_id)
        approval = (
            db.scalar(select(StoreListingApproval).where(StoreListingApproval.version_id == version.id))
            if version
            else None
        )
        if (
            not version
            or version.application_id != app.id
            or version.source_commit_sha != primary.source_commit_sha
            or version.analysis_report_id != primary.analysis_report_id
            or not version.approved_at
            or not version.provenance_verified
            or not approval
            or approval.content_sha256 != version.content_sha256
            or _canonical(version.content) != version.content_sha256
        ):
            raise HTTPException(
                status_code=409,
                detail="Every localized listing must be an approved, checksum-bound version of the same commit",
            )
        if version.locale in locales:
            raise HTTPException(
                status_code=409, detail="Release manifests allow one approved listing version per locale"
            )
        locales.add(version.locale)
        selected.append(version)
    approved_locales = set(
        db.scalars(
            select(StoreListingVersion.locale).where(
                StoreListingVersion.application_id == app.id,
                StoreListingVersion.source_commit_sha == primary.source_commit_sha,
                StoreListingVersion.analysis_report_id == primary.analysis_report_id,
                StoreListingVersion.approved_at.is_not(None),
            )
        )
    )
    missing = sorted(approved_locales - locales - set(payload.excluded_listing_locales))
    if missing:
        raise HTTPException(
            status_code=409,
            detail=(
                "Approved listings for this commit are not in the manifest: "
                + ", ".join(missing)
                + ". Include them or list them in excluded_listing_locales."
            ),
        )
    return selected


def _manifest_ready(
    db: Session, app: Application, payload: ManifestRequest, mode: str
) -> tuple[dict, list[AssetVersion]]:
    if app.simulated:
        raise HTTPException(
            status_code=409,
            detail="Simulated applications can never produce a release manifest",
        )
    artifact = db.get(BuildArtifact, payload.artifact_id)
    analysis = db.get(AnalysisReport, payload.analysis_report_id)
    listing = db.get(StoreListingVersion, payload.listing_version_id)
    compliance = db.get(ComplianceReport, payload.compliance_report_id)
    if not all((artifact, analysis, listing, compliance)):
        raise HTTPException(status_code=404, detail="Manifest evidence record was not found")
    if (analysis.summary or {}).get("simulated") or (artifact.validation or {}).get("simulated"):
        # Orchestrator simulations use deterministic fixture evidence; it can never
        # become a real release manifest in any execution mode.
        raise HTTPException(
            status_code=409,
            detail="Simulated workflow evidence cannot be used in a release manifest",
        )
    build = db.get(BuildJob, artifact.job_id)
    if (
        not build
        or build.application_id != app.id
        or not belongs_to_build(artifact.relative_path, app.id, build.id, artifact.sha256)
    ):
        raise HTTPException(
            status_code=409,
            detail="Selected artifact is not bound to a completed build for this application",
        )
    if not (
        analysis.application_id == listing.application_id == compliance.application_id == app.id
    ):
        raise HTTPException(
            status_code=409, detail="Release evidence belongs to a different application"
        )
    if not (
        build.commit_sha
        == analysis.commit_sha
        == listing.source_commit_sha
        == compliance.commit_sha
    ):
        raise HTTPException(
            status_code=409,
            detail="Artifact, analysis, listing and compliance must all refer to the same exact commit SHA",
        )
    if listing.analysis_report_id != analysis.id or compliance.analysis_report_id != analysis.id:
        raise HTTPException(
            status_code=409,
            detail="Listing and compliance evidence must reference the selected analysis report",
        )
    if artifact.artifact_type != "aab" or build.status != "completed" or not build.sign_release:
        raise HTTPException(
            status_code=409,
            detail="Release manifest requires a completed, release-signed AAB build",
        )
    if not listing.approved_at or not listing.provenance_verified:
        raise HTTPException(
            status_code=409,
            detail="A locally approved listing version with verified provenance is required",
        )
    listing_approval = db.scalar(
        select(StoreListingApproval).where(StoreListingApproval.version_id == listing.id)
    )
    listing_digest = _canonical(listing.content)
    if (
        not listing_approval
        or listing_approval.content_sha256 != listing.content_sha256
        or listing_digest != listing.content_sha256
    ):
        raise HTTPException(
            status_code=409, detail="Approved listing content checksum is stale or invalid"
        )
    listing_versions = [listing, *_approved_localized_listings(db, app, listing, payload)]
    compliance_approval = db.scalar(
        select(ComplianceApproval).where(ComplianceApproval.report_id == compliance.id)
    )
    current_compliance_fingerprint = _current_report_fingerprint(db, compliance)
    if (
        not compliance_approval
        or compliance_approval.evidence_fingerprint != current_compliance_fingerprint
    ):
        raise HTTPException(
            status_code=409,
            detail="Compliance report is missing a fresh approval for its current evidence and answers",
        )
    if compliance.readiness != "ready_for_submission_review":
        raise HTTPException(
            status_code=409,
            detail="Compliance readiness must be current and ready for submission review",
        )
    privacy_policy = db.scalar(
        select(PrivacyPolicyVersion)
        .where(PrivacyPolicyVersion.report_id == compliance.id)
        .order_by(PrivacyPolicyVersion.version_number.desc())
    )
    confirmations = {
        item.fact_key: item.value
        for item in db.scalars(
            select(DeveloperConfirmation).where(DeveloperConfirmation.report_id == compliance.id)
        )
    }
    policy_url = confirmations.get("privacy_policy_url")
    if (
        not privacy_policy
        or confirmations.get("privacy_policy_content_verified", {}).get("value") is not True
        or confirmations.get("privacy_policy_hosting_reviewed", {}).get("value") is not True
        or not isinstance(policy_url, dict)
        or not isinstance(policy_url.get("value"), str)
        or not policy_url["value"].startswith("https://")
        or "Public HTTPS URL returned a bounded successful response"
        not in str(policy_url.get("evidence", ""))
    ):
        raise HTTPException(
            status_code=409,
            detail="A current hosted privacy policy and explicit content and hosting verification are required",
        )
    if compliance.build_artifact_sha256 != artifact.sha256:
        raise HTTPException(
            status_code=409, detail="Approved compliance report is not bound to this AAB checksum"
        )
    profile = db.get(SigningProfile, build.signing_profile_id) if build.signing_profile_id else None
    validation = artifact.validation or {}
    if (
        not profile
        or profile.application_id != app.id
        or profile.test_only
        or not profile.production_approved_at
    ):
        raise HTTPException(
            status_code=409, detail="A production-approved, non-test signing profile is required"
        )
    expected_cert = (profile.expected_upload_certificate_sha256 or "").replace(":", "").lower()
    actual_cert = str(validation.get("certificate_sha256") or "").replace(":", "").lower()
    if (
        not expected_cert
        or expected_cert != actual_cert
        or validation.get("signature_status") != "signed"
    ):
        raise HTTPException(
            status_code=409,
            detail="Signed AAB certificate does not match the expected upload certificate",
        )
    if (
        validation.get("structural_validation") != "passed"
        or validation.get("bundletool_validation") != "passed"
        or validation.get("sha256") != artifact.sha256
    ):
        raise HTTPException(
            status_code=409, detail="Independent AAB integrity and bundle validation must pass"
        )
    if validation.get("publishing_eligibility") in {"ineligible", "unknown", None}:
        raise HTTPException(
            status_code=409, detail="AAB is ineligible or its publishing eligibility is unknown"
        )
    if validation.get("native_library_compatibility") not in {"passed", "no_native_libraries"}:
        raise HTTPException(
            status_code=409, detail="AAB native-library compatibility is unknown or failed"
        )
    package = app.package_name or ""
    if not package or validation.get("application_id") != package:
        raise HTTPException(
            status_code=409, detail="Verified AAB package does not match the application package"
        )
    if mode == "live":
        connection = _connection(db, app.id)
        if (
            connection.mode != "live"
            or connection.package_name != package
            or connection.status != "verified"
            or not connection.connection_approved_at
        ):
            raise HTTPException(
                status_code=409,
                detail="Live Publishing API connection must be verified for the same package",
            )
        if payload.track.casefold() != "internal":
            raise HTTPException(
                status_code=403,
                detail="Phase 7 live validation is limited to the explicitly discovered internal testing track",
            )
        if not _live_test_allowed(package):
            raise HTTPException(
                status_code=403,
                detail="Package is not present in the backend live test package allowlist",
            )
    supported_required = {"upload_aab", "sync_listing", "update_track", "upload_image"}
    required_operations = set(payload.required_operations)
    if not {"upload_aab", "sync_listing", "update_track"}.issubset(required_operations):
        raise HTTPException(
            status_code=422,
            detail="Bundle, listing and internal-track synchronization must be explicit required operations",
        )
    if required_operations - supported_required:
        raise HTTPException(
            status_code=422, detail="Manifest contains an unsupported required operation"
        )
    if len(set(payload.required_operations)) != len(payload.required_operations):
        raise HTTPException(status_code=422, detail="Required operation list contains duplicates")
    if payload.creative_asset_ids and "upload_image" not in required_operations:
        raise HTTPException(
            status_code=422,
            detail="Selected release assets require explicit image synchronization in the manifest",
        )
    if "upload_image" in required_operations and not payload.creative_asset_ids:
        raise HTTPException(
            status_code=422,
            detail="Image synchronization cannot be required without selected approved assets",
        )
    for locale, note in payload.release_notes.items():
        if not re.fullmatch(r"[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*", locale) or len(note) > 500:
            raise HTTPException(
                status_code=422,
                detail="Release notes require valid locales and at most 500 characters per locale",
            )
    selected_assets: list[AssetVersion] = []
    for asset_id in payload.creative_asset_ids:
        asset = db.get(AssetVersion, asset_id)
        if not asset or asset.application_id != app.id:
            raise HTTPException(
                status_code=404,
                detail="Selected creative asset does not belong to this application",
            )
        approval = db.scalar(
            select(AssetApproval).where(AssetApproval.asset_version_id == asset.id)
        )
        if not approval or approval.sha256 != asset.sha256 or asset.approved_sha256 != asset.sha256:
            raise HTTPException(
                status_code=409,
                detail="Selected creative asset needs current checksum-bound approval",
            )
        findings = list(
            db.scalars(
                select(AssetValidationFinding).where(
                    AssetValidationFinding.asset_version_id == asset.id
                )
            )
        )
        if any(item.severity == "error" for item in findings):
            raise HTTPException(
                status_code=409,
                detail="Selected creative asset has unresolved technical validation errors",
            )
        binding = (asset.provenance or {}).get("release_binding") or {}
        if binding and binding.get("commit_sha") not in (None, analysis.commit_sha):
            raise HTTPException(
                status_code=409,
                detail="Creative asset is bound to a different release commit",
            )
        if (
            asset.kind == "actual-gameplay-capture"
            and asset.provenance.get("source_commit_sha") != analysis.commit_sha
        ):
            raise HTTPException(
                status_code=409,
                detail="Gameplay screenshot is not verified against the selected release commit",
            )
        if (
            mode == "live"
            and asset.kind == "actual-gameplay-capture"
            and not asset.provenance.get("apk_sha256")
        ):
            raise HTTPException(
                status_code=409, detail="Unverified gameplay captures cannot enter a live release"
            )
        if not _asset_file_valid(asset):
            raise HTTPException(
                status_code=409,
                detail="Creative asset is missing or failed SHA-256 integrity verification",
            )
        selected_assets.append(asset)
    artifact_root = Path(settings.build_artifact_dir).expanduser()
    try:
        artifact_ok = bool(build) and verified_path(
            artifact_root, artifact.relative_path, artifact.sha256
        ).is_file()
    except RuntimeError:  # missing, modified, symlinked or escaping artifact files
        artifact_ok = False
    if not artifact_ok:
        raise HTTPException(
            status_code=409, detail="AAB could not be verified in immutable artifact storage"
        )
    try:
        version_code = int(validation.get("version_code"))
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=409,
            detail="AAB version code is unknown and cannot be included in a release",
        ) from None
    version_name_value = validation.get("version_name")
    if not isinstance(version_name_value, str) or not version_name_value.strip():
        raise HTTPException(
            status_code=409,
            detail="AAB version name is unknown and cannot be included in a release",
        )
    version_name = version_name_value.strip()
    analysis_version_code = _listed_field(analysis.summary, "version_code")
    analysis_version_name = _listed_field(analysis.summary, "version_name")
    if analysis_version_code is None or analysis_version_name is None:
        raise HTTPException(
            status_code=409,
            detail="Static analysis has unresolved version metadata required for release verification",
        )
    if analysis_version_code not in (str(version_code), version_code):
        raise HTTPException(
            status_code=409, detail="AAB version code differs from static analysis evidence"
        )
    if analysis_version_name != version_name:
        raise HTTPException(
            status_code=409, detail="AAB version name differs from static analysis evidence"
        )
    excluded = {
        operation: "Explicitly excluded in release manifest"
        for operation in supported_required - required_operations
    }
    manifest = {
        "application_id": app.id,
        "package_name": package,
        "commit_sha": analysis.commit_sha,
        "analysis_report_id": analysis.id,
        "artifact_id": artifact.id,
        "artifact_sha256": artifact.sha256,
        "version_code": version_code,
        "version_name": version_name,
        "expected_upload_certificate_sha256": expected_cert,
        "artifact_validation": {
            key: validation.get(key)
            for key in (
                "structural_validation",
                "bundletool_validation",
                "signature_status",
                "publishing_eligibility",
                "native_library_compatibility",
            )
        },
        "listing_version_id": listing.id,
        "listing_content_sha256": listing.content_sha256,
        "listing_versions": [
            {"id": item.id, "locale": item.locale, "content_sha256": item.content_sha256}
            for item in sorted(listing_versions, key=lambda row: row.locale)
        ],
        "excluded_listing_locales": sorted(set(payload.excluded_listing_locales)),
        "approved_creative_assets": [
            {"id": item.id, "sha256": item.sha256, "kind": item.kind} for item in selected_assets
        ],
        "compliance_report_id": compliance.id,
        "compliance_fingerprint": current_compliance_fingerprint,
        "privacy_policy_version": privacy_policy.version_number,
        "privacy_policy_sha256": hashlib.sha256(
            privacy_policy.content_markdown.encode("utf-8")
        ).hexdigest(),
        "signing_profile_id": profile.id,
        "signing_profile_certificate_sha256": expected_cert,
        "execution_mode": mode,
        "required_operations": sorted(required_operations),
        "excluded_operations": excluded,
        "track": payload.track,
        "release_notes": payload.release_notes,
        "required_listing_locales": sorted(
            {*(item.locale for item in listing_versions), *payload.release_notes.keys()}
        ),
        "intended_status": payload.intended_status,
        "rollout_fraction": payload.rollout_fraction,
    }
    return manifest, selected_assets


def _connection_json(row: GooglePlayConnection) -> dict:
    return {
        "id": row.id,
        "application_id": row.application_id,
        "mode": row.mode,
        "package_name": row.package_name,
        "credential_reference": row.credential_reference,
        "credential_configured": (
            row.credential_reference == "service_account_file_env"
            and bool(settings.google_play_credentials_file)
        )
        or row.credential_reference == "application_default_credentials",
        "status": row.status,
        "connection_approved": bool(row.connection_approved_at),
        "last_checked_at": _iso(row.last_checked_at),
        "last_error_code": row.last_error_code,
        "credential_expires_at": _iso(row.credential_expires_at),
    }


_REQUESTS_SENT: set[str] = set()
_REQUESTS_SENT_LOCK = threading.Lock()


def mark_request_sent(job_id: str) -> None:
    with _REQUESTS_SENT_LOCK:
        _REQUESTS_SENT.add(job_id)


def request_was_sent(job_id: str) -> bool:
    """Whether any Google request for this job passed the final guard (consumes the mark)."""
    with _REQUESTS_SENT_LOCK:
        sent = job_id in _REQUESTS_SENT
        _REQUESTS_SENT.discard(job_id)
    return sent


def _publisher_with_live_guard(
    db: Session,
    connection: GooglePlayConnection,
    manifest: ReleaseManifest | None = None,
    job: PublishingJob | None = None,
):
    def guard(client: GooglePlayApiClient) -> None:
        try:
            _guard_checks(client)
        except HTTPException as exc:
            # A failed pre-request check means nothing was sent: a definite failure.
            raise GooglePlayError("pre_request_check_failed", str(exc.detail)) from exc
        if job is not None:
            mark_request_sent(job.id)

    def _guard_checks(client: GooglePlayApiClient) -> None:
        db.expire(connection)
        db.refresh(connection)
        approved_until = _utc(connection.connection_approval_expires_at)
        if (
            settings.google_play_mode != "live"
            or connection.mode != "live"
            or not _live_test_allowed(connection.package_name)
            or connection.credential_identity_hash != client.credential_identity_hash
            or connection.approved_credential_identity_hash != client.credential_identity_hash
            or connection.status not in {"verified", "connection_test_approved"}
            or not connection.connection_approved_at
            or not approved_until
            or approved_until <= datetime.now(UTC)
        ):
            raise GooglePlayError(
                "live_configuration_changed",
                "Live Google Play configuration, package allowlist, or authorized principal changed; request stopped before sending.",
            )
        if manifest and job:
            current_job = db.get(PublishingJob, job.id)
            if (
                not current_job
                or current_job.worker_id != job.worker_id
                or current_job.lease_generation != job.lease_generation
                or current_job.state != "running"
            ):
                raise GooglePlayError(
                    "worker_lease_lost",
                    "Publishing worker ownership changed before the Google request.",
                )
            if current_job.deadline_at and (
                _utc(current_job.deadline_at) or datetime.min.replace(tzinfo=UTC)
            ) <= datetime.now(UTC):
                raise GooglePlayError(
                    "deadline_exceeded",
                    "Publishing operation deadline elapsed before the Google request.",
                )
            _fresh_manifest(db, manifest, "live")
            operation = current_job.operation
            action = APPROVAL_FOR_OPERATION.get(operation, operation)
            operation_payload = current_job.operation_payload or {}
            edit_session_id = operation_payload.get("edit_session_id")
            if operation == "create_edit":
                if connection.active_edit_job_id != current_job.id:
                    raise GooglePlayError(
                        "edit_lock_lost", "Exclusive edit ownership changed before Google request."
                    )
            elif edit_session_id:
                edit = db.get(PlayEditSession, edit_session_id)
                if (
                    not edit
                    or (
                        connection.active_edit_job_id != edit.job_id
                        and operation not in {"reconcile"}
                    )
                    or (operation != "reconcile" and edit.active_operation_job_id != current_job.id)
                ):
                    raise GooglePlayError(
                        "edit_lock_lost", "Exclusive edit ownership changed before Google request."
                    )
            preview = _approval_preview(
                db,
                manifest,
                action,
                "live",
                operation_payload,
                edit_session_id,
                client.credential_identity_hash,
                operation_payload.get("confirm_no_unrelated_pending_changes") is True,
            )
            _require_approval(
                db,
                manifest,
                action,
                mode="live",
                credential_identity_hash=client.credential_identity_hash,
                operation_payload=operation_payload,
                edit_session_id=edit_session_id,
                preview=preview,
                job_id=current_job.id,
            )

    publisher = make_publisher(
        "live",
        connection.package_name,
        credential_reference=connection.credential_reference,
        before_request=guard,
    )
    if not isinstance(publisher, GooglePlayApiClient):
        raise GooglePlayError(
            "live_adapter_unavailable", "Live Google Play adapter is unavailable."
        )
    publisher._api()  # Load the explicitly selected source and resolve its principal without an API request.
    return publisher


def _job_json(job: PublishingJob) -> dict:
    return {
        "id": job.id,
        "application_id": job.application_id,
        "manifest_id": job.manifest_id,
        "mode": job.mode,
        "operation": job.operation,
        "state": job.state,
        "progress": job.progress,
        "cancel_requested": job.cancel_requested,
        "error_code": job.error_code,
        "created_at": _iso(job.created_at),
        "updated_at": _iso(job.updated_at),
    }


@router.put("/applications/{application_id}/google-play/connection")
def configure_connection(
    application_id: str,
    payload: ConnectionRequest,
    db: Session = Depends(get_db),
    user: str = Depends(current_user),
) -> dict:
    app = _application(db, application_id)
    if app.simulated and payload.mode != "mock":
        raise HTTPException(
            status_code=409,
            detail="Simulated applications are isolated from Google Play and Play Console",
        )
    expected_package = application_package(db, app)
    if expected_package is None and app.simulated:
        latest = db.scalar(
            select(AnalysisReport)
            .where(AnalysisReport.application_id == application_id)
            .order_by(AnalysisReport.created_at.desc())
        )
        expected_package = _listed_field(latest.summary, "application_id") if latest else None
    if not expected_package or expected_package != payload.package_name:
        raise HTTPException(
            status_code=409, detail="Package name must match current Android analysis evidence"
        )
    if payload.mode == "live" and settings.google_play_mode != "live":
        raise HTTPException(
            status_code=409, detail="Requested mode is not enabled by backend configuration"
        )
    if payload.mode == "live" and not _live_test_allowed(payload.package_name):
        raise HTTPException(
            status_code=403,
            detail="Package is not present in the backend live test package allowlist",
        )
    if payload.mode == "live" and not payload.credential_reference:
        raise HTTPException(
            status_code=422, detail="Live mode requires a protected credential reference"
        )
    if (
        payload.mode == "live"
        and payload.credential_reference == "service_account_file_env"
        and not settings.google_play_credentials_file
    ):
        raise HTTPException(
            status_code=409,
            detail="Google Play service-account file reference is not configured in backend environment",
        )
    row = db.scalar(
        select(GooglePlayConnection).where(GooglePlayConnection.application_id == app.id)
    )
    if row and row.active_edit_job_id:
        raise HTTPException(
            status_code=409,
            detail="An existing Play edit must be committed, abandoned, or reconciled before changing connection configuration",
        )
    if row is None:
        row = GooglePlayConnection(
            application_id=app.id,
            mode=payload.mode,
            package_name=payload.package_name,
            credential_reference=payload.credential_reference,
            status="configured_not_verified",
        )
        db.add(row)
    else:
        row.mode, row.package_name, row.credential_reference = (
            payload.mode,
            payload.package_name,
            payload.credential_reference,
        )
        row.status, row.last_error_code, row.last_checked_at = "configured_not_verified", None, None
        row.connection_approved_at = row.connection_approved_by = None
        row.connection_approval_expires_at = None
        row.credential_identity_hash = row.approved_credential_identity_hash = None
    db.add(
        SanitizedAuditLog(
            application_id=app.id,
            actor=user,
            action="configure_connection",
            state=row.status,
            details={
                "package_name": payload.package_name,
                "mode": payload.mode,
                "credential_reference": payload.credential_reference,
            },
        )
    )
    db.commit()
    db.refresh(row)
    return _connection_json(row)


@router.get("/applications/{application_id}/google-play/connection")
def get_connection(
    application_id: str, db: Session = Depends(get_db), _: str = Depends(current_user)
) -> dict:
    _application(db, application_id)
    row = db.scalar(
        select(GooglePlayConnection).where(GooglePlayConnection.application_id == application_id)
    )
    return (
        _connection_json(row)
        if row
        else {
            "application_id": application_id,
            "status": "not_configured",
            "mode": settings.google_play_mode,
        }
    )


@router.post("/applications/{application_id}/google-play/connection/approve")
def approve_connection(
    application_id: str,
    payload: ConnectionApprovalRequest,
    db: Session = Depends(get_db),
    user: str = Depends(current_user),
) -> dict:
    row = _connection(db, application_id)
    if row.mode != "mock" and _application(db, application_id).simulated:
        raise HTTPException(
            status_code=409,
            detail="Simulated applications are isolated from Google Play and Play Console",
        )
    if payload.package_name != row.package_name or payload.authorize_connection_test is not True:
        raise HTTPException(
            status_code=422,
            detail="Confirm the exact package and authorize a temporary Publishing API edit health check",
        )
    if row.mode == "live":
        if settings.google_play_mode != "live" or not _live_test_allowed(row.package_name):
            raise HTTPException(
                status_code=403,
                detail="Live connection tests require the backend live gate and an allowlisted internal test package",
            )
        try:
            publisher = make_publisher(
                "live", row.package_name, credential_reference=row.credential_reference
            )
            publisher._api()
        except GooglePlayError as exc:
            raise HTTPException(
                status_code=409, detail=f"Selected credential source is unavailable ({exc.code})."
            ) from None
        row.credential_identity_hash = publisher.credential_identity_hash
        row.approved_credential_identity_hash = publisher.credential_identity_hash
    row.connection_approved_at, row.connection_approved_by = datetime.now(UTC), user
    row.connection_approval_expires_at = datetime.now(UTC) + timedelta(hours=8)
    row.status = "connection_test_approved"
    db.add(
        SanitizedAuditLog(
            application_id=application_id,
            actor=user,
            action="connection_test_approval",
            state="approved",
            details={"package_name": row.package_name, "mode": row.mode},
        )
    )
    db.commit()
    return _connection_json(row)


@router.post("/applications/{application_id}/google-play/connection/test")
def test_connection(
    application_id: str, db: Session = Depends(get_db), _: str = Depends(current_user)
) -> dict:
    row = _connection(db, application_id)
    if row.mode != "mock" and _application(db, application_id).simulated:
        raise HTTPException(
            status_code=409,
            detail="Simulated applications are isolated from Google Play and Play Console",
        )
    if row.active_edit_job_id:
        raise HTTPException(
            status_code=409,
            detail="A publishing edit is active; connection testing will not create a competing edit",
        )
    if row.status == "cleanup_required":
        raise HTTPException(
            status_code=409,
            detail="A previous temporary edit may remain open; reconcile it before another connection test",
        )
    if row.mode == "dry_run":
        return {
            "status": "prepared_locally",
            "external_request_made": False,
            "package_name": row.package_name,
            "permission_diagnostic": "not tested; dry-run mode does not contact Google Play",
        }
    if row.mode == "mock":
        publisher = make_publisher("mock", row.package_name)
        edit = publisher.create_edit()
        tracks = publisher.tracks(edit["id"])
        listings = publisher.listings(edit["id"])
        bundles = publisher.bundles(edit["id"])
        publisher.delete_edit(edit["id"])
        edit = None
        row.status, row.last_error_code, row.last_checked_at = "simulated", None, datetime.now(UTC)
        db.commit()
        return {
            "status": "simulated",
            "external_request_made": False,
            "package_name": row.package_name,
            "tracks": tracks,
            "listings": listings,
            "bundles": bundles,
            "simulated": True,
        }
    if not row.connection_approved_at:
        raise HTTPException(
            status_code=409,
            detail="Connection test requires an explicit package-bound approval; it creates and deletes a temporary edit",
        )
    if not _live_test_allowed(row.package_name):
        raise HTTPException(
            status_code=403,
            detail="Package is not present in the backend live test package allowlist",
        )
    edit = None
    cleanup_attempted = False
    temporary_lock = None
    shared_lease = None
    lock_acquired = False
    try:
        publisher = _publisher_with_live_guard(db, row)
        approved_until = _utc(row.connection_approval_expires_at)
        if (
            not approved_until
            or approved_until <= datetime.now(UTC)
            or row.approved_credential_identity_hash != publisher.credential_identity_hash
        ):
            raise HTTPException(
                status_code=409,
                detail="Connection test approval is expired or bound to another Google principal",
            )
        temporary_lock = db.scalar(
            select(GooglePlayPackageLock).where(
                GooglePlayPackageLock.package_name == row.package_name,
                GooglePlayPackageLock.credential_identity_hash
                == publisher.credential_identity_hash,
            )
        )
        if temporary_lock and temporary_lock.state != "released":
            temporary_lock = None
            raise HTTPException(
                status_code=409,
                detail="This package and Google principal already have an active or uncertain Publishing API edit",
            )
        if not acquire_package_lease(
            db,
            row.package_name,
            "connection_test",
            str(uuid4()),
            publisher.credential_identity_hash,
        ):
            db.rollback()
            raise HTTPException(
                status_code=409, detail="This package is locked by another Play Console workflow"
            )
        shared_lease = current_lease(db, row.package_name)
        if temporary_lock:
            temporary_lock.publishing_job_id, temporary_lock.state = None, "held"
        else:
            temporary_lock = GooglePlayPackageLock(
                package_name=row.package_name,
                credential_identity_hash=publisher.credential_identity_hash,
                publishing_job_id=None,
                state="held",
            )
            db.add(temporary_lock)
        db.commit()
        lock_acquired = True
        edit = publisher.create_edit()
        track_rows, listing_rows, bundle_rows = (
            publisher.tracks(edit["id"]),
            publisher.listings(edit["id"]),
            publisher.bundles(edit["id"]),
        )
        # Read current store metadata through the supported edit-scoped API.
        try:
            details = (
                publisher._execute(
                    "app details retrieval",
                    publisher._api()
                    .edits()
                    .details()
                    .get(packageName=row.package_name, editId=edit["id"]),
                )
                if isinstance(publisher, GooglePlayApiClient)
                else {}
            )
        except GooglePlayError:
            details = {"status": "unsupported_or_unavailable"}
        cleanup_attempted = True
        publisher.delete_edit(edit["id"])
        edit = None
        temporary_lock.state = "released"
        row.status, row.last_error_code, row.last_checked_at = "verified", None, datetime.now(UTC)
        db.add(
            SanitizedAuditLog(
                application_id=application_id,
                actor=row.connection_approved_by or "unknown",
                action="connection_health_check",
                state="verified",
                details={
                    "package_name": row.package_name,
                    "tracks_count": len(track_rows),
                    "listing_locales": [item.get("language") for item in listing_rows],
                    "bundle_versions": [item.get("versionCode") for item in bundle_rows],
                },
            )
        )
        # Snapshot track IDs discovered from this account, not a hard-coded list.
        for item in track_rows:
            track_id = item.get("track")
            if track_id:
                # Connection probe edits are recorded as a closed health-check session.
                db.add(
                    SanitizedAuditLog(
                        application_id=application_id,
                        actor=row.connection_approved_by or "unknown",
                        action="track_discovery",
                        state="observed",
                        details={"track_id": track_id, "package_name": row.package_name},
                    )
                )
        db.commit()
        return {
            "status": "verified",
            "external_request_made": True,
            "package_name": row.package_name,
            "tracks": _safe_external(track_rows),
            "listings": _safe_external(listing_rows),
            "existing_bundles": _safe_external(bundle_rows),
            "application_details": _safe_external(details),
            "capability_note": "Publishing API requires an edit to read existing listings, tracks and bundle metadata; the temporary edit was deleted.",
        }
    except GooglePlayError as exc:
        if exc.outcome_unknown:
            row.status, row.last_error_code = "cleanup_required", "external_edit_outcome_unknown"
        elif edit and cleanup_attempted:
            row.status, row.last_error_code = "cleanup_required", "edit_cleanup_failed"
        else:
            row.status, row.last_error_code = (
                "authentication_error" if exc.code == "authentication" else "permission_error",
                exc.code,
            )
        row.last_checked_at = datetime.now(UTC)
        if lock_acquired and temporary_lock:
            temporary_lock.state = "blocked" if edit or exc.outcome_unknown else "released"
        if lock_acquired and shared_lease:
            shared_lease.state = (
                "blocked"
                if edit or exc.outcome_unknown or row.status == "cleanup_required"
                else "released"
            )
        db.commit()
        raise HTTPException(
            status_code=502, detail=f"Google Play connection test failed ({exc.code})."
        ) from None
    finally:
        if edit and not cleanup_attempted:
            try:
                cleanup_attempted = True
                publisher.delete_edit(edit["id"])
                edit = None
            except GooglePlayError:
                row.status, row.last_error_code = "cleanup_required", "edit_cleanup_failed"
        if lock_acquired and temporary_lock:
            temporary_lock.state = (
                "blocked" if edit or row.status == "cleanup_required" else "released"
            )
        if lock_acquired and shared_lease:
            shared_lease.state = (
                "blocked" if edit or row.status == "cleanup_required" else "released"
            )
            db.commit()


@router.post("/applications/{application_id}/google-play/connection/manual-cleanup-reconciliation")
def manually_reconcile_connection_cleanup(
    application_id: str,
    payload: ManualConnectionCleanupRequest,
    db: Session = Depends(get_db),
    user: str = Depends(current_user),
) -> dict:
    row = _connection(db, application_id)
    note = redact_secrets(payload.evidence_note.strip())
    if payload.package_name != row.package_name or row.status != "cleanup_required":
        raise HTTPException(
            status_code=409,
            detail="No uncertain temporary edit for this exact package is awaiting reconciliation",
        )
    if not payload.developer_confirmed or not payload.verified_no_open_edit:
        raise HTTPException(
            status_code=422,
            detail="Review Play Console and confirm there is no open temporary edit before releasing the package lock",
        )
    if len(note) < 20 or contains_secret_material(note):
        raise HTTPException(
            status_code=422,
            detail="Provide a redacted observation summary without authentication material",
        )
    lease = db.get(PlayConsolePackageLease, row.package_name)
    if not lease or lease.owner_kind != "connection_test" or lease.state != "blocked":
        raise HTTPException(
            status_code=409, detail="The package lock is not an uncertain connection-test lock"
        )
    package_locks = list(
        db.scalars(
            select(GooglePlayPackageLock).where(
                GooglePlayPackageLock.package_name == row.package_name,
                GooglePlayPackageLock.credential_identity_hash == row.credential_identity_hash,
            )
        )
    )
    if any(
        lock.publishing_job_id is not None and lock.state != "released" for lock in package_locks
    ):
        raise HTTPException(
            status_code=409,
            detail="A publishing release still owns this package; reconcile that exact release separately",
        )
    for lock in package_locks:
        if lock.publishing_job_id is None:
            lock.state = "released"
    lease.state = "released"
    row.status, row.last_error_code, row.last_checked_at = (
        "cleanup_reconciled",
        None,
        datetime.now(UTC),
    )
    db.add(
        SanitizedAuditLog(
            application_id=application_id,
            actor=user,
            action="manual_connection_cleanup_reconciliation",
            state="confirmed_no_open_edit",
            details={"package_name": row.package_name, "observation": note},
        )
    )
    db.commit()
    return {
        "package_name": row.package_name,
        "state": row.status,
        "lock_released": True,
        "confirmed_by": user,
        "confirmed_at": _iso(datetime.now(UTC)),
    }


@router.post("/applications/{application_id}/google-play/manifests", status_code=201)
def create_manifest(
    application_id: str,
    payload: ManifestRequest,
    db: Session = Depends(get_db),
    _: str = Depends(current_user),
) -> dict:
    app = _application(db, application_id)
    connection = db.scalar(
        select(GooglePlayConnection).where(GooglePlayConnection.application_id == app.id)
    )
    mode = connection.mode if connection else settings.google_play_mode
    identity = connection.credential_identity_hash if connection and mode == "live" else None
    data, _ = _manifest_ready(db, app, payload, mode)
    data["credential_identity_hash"] = identity
    data["rollout_fraction"] = payload.rollout_fraction
    digest = _canonical(data)
    row = ReleaseManifest(
        application_id=app.id,
        artifact_id=payload.artifact_id,
        analysis_report_id=payload.analysis_report_id,
        listing_version_id=payload.listing_version_id,
        compliance_report_id=payload.compliance_report_id,
        commit_sha=data["commit_sha"],
        package_name=data["package_name"],
        version_code=data["version_code"],
        version_name=data["version_name"],
        artifact_sha256=data["artifact_sha256"],
        certificate_sha256=data["expected_upload_certificate_sha256"],
        creative_asset_ids=payload.creative_asset_ids,
        track=payload.track,
        release_notes=payload.release_notes,
        intended_status=payload.intended_status,
        execution_mode=mode,
        credential_identity_hash=identity,
        required_operations=data["required_operations"],
        excluded_operations=data["excluded_operations"],
        manifest=data,
        fingerprint=digest,
    )
    db.add(row)
    try:
        db.commit()
        db.refresh(row)
    except IntegrityError:
        db.rollback()
        row = db.scalar(
            select(ReleaseManifest).where(
                ReleaseManifest.application_id == app.id, ReleaseManifest.fingerprint == digest
            )
        )
    return {
        "id": row.id,
        "application_id": row.application_id,
        "package_name": row.package_name,
        "commit_sha": row.commit_sha,
        "manifest": row.manifest,
        "fingerprint": row.fingerprint,
        "approved": bool(row.approved_at),
        "state": "prepared_locally",
    }


@router.get("/applications/{application_id}/google-play/manifests")
def manifest_history(
    application_id: str, db: Session = Depends(get_db), _: str = Depends(current_user)
) -> list[dict]:
    _application(db, application_id)
    return [
        {
            "id": row.id,
            "package_name": row.package_name,
            "commit_sha": row.commit_sha,
            "version_code": row.version_code,
            "version_name": row.version_name,
            "track": row.track,
            "creative_asset_ids": row.creative_asset_ids,
            "fingerprint": row.fingerprint,
            "approved": bool(row.approved_at),
            "created_at": _iso(row.created_at),
        }
        for row in db.scalars(
            select(ReleaseManifest)
            .where(ReleaseManifest.application_id == application_id)
            .order_by(ReleaseManifest.created_at.desc())
            .limit(50)
        )
    ]


@router.get("/applications/{application_id}/google-play/manifests/{manifest_id}")
def get_manifest(
    application_id: str,
    manifest_id: str,
    db: Session = Depends(get_db),
    _: str = Depends(current_user),
) -> dict:
    row = _manifest(db, application_id, manifest_id)
    return {
        "id": row.id,
        "manifest": row.manifest,
        "fingerprint": row.fingerprint,
        "approved": bool(row.approved_at),
        "approved_by": row.approved_by,
        "approval_fingerprints": {
            action: _approval_fingerprint(
                row,
                action,
                mode=row.execution_mode,
                credential_identity_hash=row.credential_identity_hash,
                developer_authorized=True,
            )
            for action in sorted(APPROVAL_ACTIONS)
        },
        "state": "approved_internally" if row.approved_at else "prepared_locally",
    }


@router.post("/applications/{application_id}/google-play/manifests/{manifest_id}/approval-preview")
def preview_manifest_action(
    application_id: str,
    manifest_id: str,
    payload: ApprovalPreviewRequest,
    db: Session = Depends(get_db),
    _: str = Depends(current_user),
) -> dict:
    row = _manifest(db, application_id, manifest_id)
    if payload.action not in APPROVAL_ACTIONS:
        raise HTTPException(status_code=422, detail="Unsupported approval action")
    operation = {
        "listing_update": "sync_listing",
        "image_upload": "upload_image",
        "track_update": "update_track",
    }.get(payload.action, payload.action)
    operation_payload = _validate_operation_payload(operation, payload.operation_payload)
    if payload.action == "create_edit" and payload.edit_session_id is not None:
        raise HTTPException(
            status_code=422, detail="Create edit approval cannot be bound to a nonexistent edit"
        )
    if (
        payload.action not in {"create_edit", "production_rollout"}
        and payload.edit_session_id is None
    ):
        raise HTTPException(status_code=422, detail="Approval must identify the exact edit session")
    identity = _approval_identity(db, row, payload.mode)
    _fresh_manifest(db, row, payload.mode)
    preview = _approval_preview(
        db,
        row,
        payload.action,
        payload.mode,
        operation_payload,
        payload.edit_session_id,
        identity,
        payload.confirm_no_unrelated_pending_changes,
    )
    fingerprint = _approval_fingerprint(
        row,
        payload.action,
        mode=payload.mode,
        credential_identity_hash=identity,
        operation_payload=operation_payload,
        edit_session_id=payload.edit_session_id,
        preview=preview,
        developer_authorized=True,
    )
    return {
        "action": payload.action,
        "fingerprint": fingerprint,
        "external_change_preview": preview,
        "preview_fingerprint": _canonical(preview),
        "mode": payload.mode,
        "expires_in_seconds": 600,
    }


@router.post("/applications/{application_id}/google-play/manifests/{manifest_id}/approve")
def approve_manifest_action(
    application_id: str,
    manifest_id: str,
    payload: ApprovalRequest,
    db: Session = Depends(get_db),
    user: str = Depends(current_user),
) -> dict:
    row = _manifest(db, application_id, manifest_id)
    if (
        payload.action not in APPROVAL_ACTIONS
        or not payload.acknowledge_action
        or not payload.developer_authorized
    ):
        raise HTTPException(
            status_code=422, detail="Choose a supported action and explicitly acknowledge it"
        )
    operation = {
        "listing_update": "sync_listing",
        "image_upload": "upload_image",
        "track_update": "update_track",
    }.get(payload.action, payload.action)
    operation_payload = _validate_operation_payload(operation, payload.operation_payload)
    identity = _approval_identity(db, row, payload.mode)
    _fresh_manifest(db, row, payload.mode)
    expected_preview = _approval_preview(
        db,
        row,
        payload.action,
        payload.mode,
        operation_payload,
        payload.edit_session_id,
        identity,
        payload.confirm_no_unrelated_pending_changes,
    )
    if payload.external_change_preview != expected_preview:
        raise HTTPException(
            status_code=409,
            detail="Approval preview is stale or differs from the exact current before/after change",
        )
    expected = _approval_fingerprint(
        row,
        payload.action,
        mode=payload.mode,
        credential_identity_hash=identity,
        operation_payload=operation_payload,
        edit_session_id=payload.edit_session_id,
        preview=expected_preview,
        developer_authorized=True,
    )
    if payload.fingerprint != expected:
        raise HTTPException(
            status_code=409,
            detail="Approval fingerprint does not match the exact mode, credential, payload, edit, preview and release",
        )
    if row.track.casefold() == "production" and payload.action in {
        "track_update",
        "commit_edit",
        "production_rollout",
    }:
        raise HTTPException(
            status_code=403, detail="Production rollout is disabled by backend configuration"
        )
    if payload.action == "production_rollout":
        raise HTTPException(
            status_code=403, detail="Production rollout is disabled throughout Phase 7"
        )
    approval = db.scalar(
        select(PublishingApproval).where(
            PublishingApproval.manifest_id == row.id,
            PublishingApproval.action == payload.action,
            PublishingApproval.fingerprint == expected,
        )
    )
    now = datetime.now(UTC)
    if approval:
        approval.execution_mode, approval.credential_identity_hash = payload.mode, identity
        approval.operation_payload_fingerprint = _canonical(operation_payload)
        approval.destination_track, approval.edit_session_id = row.track, payload.edit_session_id
        approval.preview_fingerprint, approval.external_change_preview = (
            _canonical(expected_preview),
            expected_preview,
        )
        approval.developer_authorized, approval.expires_at = True, now + timedelta(minutes=10)
        approval.approved_by, approval.approved_at = user, now
        approval.consumed_by_job_id = None
    else:
        approval = PublishingApproval(
            application_id=application_id,
            manifest_id=row.id,
            action=payload.action,
            fingerprint=expected,
            execution_mode=payload.mode,
            credential_identity_hash=identity,
            operation_payload_fingerprint=_canonical(operation_payload),
            destination_track=row.track,
            edit_session_id=payload.edit_session_id,
            preview_fingerprint=_canonical(expected_preview),
            developer_authorized=True,
            external_change_preview=expected_preview,
            expires_at=now + timedelta(minutes=10),
            approved_by=user,
            approved_at=now,
        )
        db.add(approval)
    db.add(
        SanitizedAuditLog(
            application_id=application_id,
            actor=user,
            action=f"approve:{payload.action}",
            state="approved_internally",
            fingerprint=expected,
            details={
                "package_name": row.package_name,
                "track": row.track,
                "mode": payload.mode,
                "preview_fingerprint": _canonical(expected_preview),
            },
        )
    )
    try:
        if payload.action == "create_edit":
            row.approved_at, row.approved_by = datetime.now(UTC), user
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=409, detail="This exact action and fingerprint already have an approval"
        ) from exc
    return {
        "approval_id": approval.id,
        "action": payload.action,
        "fingerprint": expected,
        "approved_by": user,
        "approved_at": _iso(approval.approved_at),
        "external_action_performed": False,
    }


@router.post(
    "/applications/{application_id}/google-play/manifests/{manifest_id}/jobs", status_code=201
)
def create_publishing_job(
    application_id: str,
    manifest_id: str,
    payload: JobRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
    db: Session = Depends(get_db),
    _: str = Depends(current_user),
) -> dict:
    manifest = _manifest(db, application_id, manifest_id)
    if payload.mode != manifest.execution_mode:
        raise HTTPException(
            status_code=409,
            detail="Publishing job mode must match the immutable release manifest execution mode",
        )
    if payload.mode == "live" and (
        settings.google_play_mode != "live" or not _live_test_allowed(manifest.package_name)
    ):
        raise HTTPException(
            status_code=403,
            detail="Live publishing requires the backend gate and package allowlist",
        )
    _fresh_manifest(db, manifest, payload.mode)
    key = (idempotency_key or "").strip()
    if len(key) < 8:
        raise HTTPException(
            status_code=422,
            detail="Publishing jobs require an Idempotency-Key of at least 8 characters",
        )
    prior = db.scalar(
        select(PublishingJob).where(
            PublishingJob.application_id == application_id, PublishingJob.idempotency_key == key
        )
    )
    if prior:
        if prior.manifest_id != manifest.id or prior.mode != payload.mode:
            raise HTTPException(
                status_code=409,
                detail="Idempotency key already identifies a different publishing request",
            )
        return _job_json(prior)
    row = PublishingJob(
        application_id=application_id,
        manifest_id=manifest.id,
        mode=payload.mode,
        idempotency_key=key,
        operation="prepare",
        operation_payload={},
        state="prepared",
        progress="Release manifest is prepared locally",
        deadline_at=datetime.now(UTC) + timedelta(minutes=30),
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return _job_json(row)


@router.get("/applications/{application_id}/google-play/jobs")
def publishing_history(
    application_id: str, db: Session = Depends(get_db), _: str = Depends(current_user)
) -> list[dict]:
    _application(db, application_id)
    return [
        _job_json(row)
        for row in db.scalars(
            select(PublishingJob)
            .where(PublishingJob.application_id == application_id)
            .order_by(PublishingJob.created_at.desc())
            .limit(100)
        )
    ]


@router.get("/applications/{application_id}/google-play/jobs/{job_id}")
def get_publishing_job(
    application_id: str, job_id: str, db: Session = Depends(get_db), _: str = Depends(current_user)
) -> dict:
    return _job_json(_job(db, application_id, job_id))


@router.post("/applications/{application_id}/google-play/jobs/{job_id}/cancel")
def cancel_publishing_job(
    application_id: str, job_id: str, db: Session = Depends(get_db), _: str = Depends(current_user)
) -> dict:
    job = _job(db, application_id, job_id)
    if job.state != "queued":
        raise HTTPException(
            status_code=409,
            detail="Only queued operations can be cancelled; a running HTTP request cannot be safely interrupted",
        )
    job.state, job.cancel_requested, job.progress = (
        "cancelled",
        True,
        "Cancelled before worker execution; no external request was made",
    )
    edit_id = (job.operation_payload or {}).get("edit_session_id")
    if edit_id:
        db.execute(
            update(PlayEditSession)
            .where(PlayEditSession.id == edit_id, PlayEditSession.active_operation_job_id == job.id)
            .values(active_operation_job_id=None)
        )
    if job.operation == "create_edit":
        connection = _connection(db, application_id)
        if connection.active_edit_job_id == job.id:
            connection.active_edit_job_id = None
        _release_package_lock(db, job.id)
    db.commit()
    return _job_json(job)


@router.post("/applications/{application_id}/google-play/jobs/{job_id}/operations", status_code=202)
def enqueue_operation(
    application_id: str,
    job_id: str,
    payload: OperationRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
    db: Session = Depends(get_db),
    _: str = Depends(current_user),
) -> dict:
    parent = _job(db, application_id, job_id)
    operation_payload = _validate_operation_payload(payload.operation, payload.payload)
    if contains_secret_material(json.dumps(payload.payload, ensure_ascii=False)):
        raise HTTPException(
            status_code=422, detail="Operation payload contains credential-like material"
        )
    if parent.state in {"queued", "running", "unknown", "failed", "cancelled"}:
        raise HTTPException(
            status_code=409,
            detail="Continue from a prepared or completed job; uncertain jobs must be reconciled first",
        )
    manifest = _manifest(db, application_id, parent.manifest_id)
    if parent.mode != manifest.execution_mode:
        raise HTTPException(
            status_code=409, detail="A mock or dry-run manifest cannot be reused for live execution"
        )
    if parent.mode == "live" and settings.google_play_mode != "live":
        raise HTTPException(
            status_code=409,
            detail="Live Publishing API mode is disabled by current backend configuration",
        )
    edit_id = operation_payload.get("edit_session_id")
    edit = None
    if edit_id:
        edit = db.get(PlayEditSession, edit_id)
        if (
            not edit
            or edit.application_id != application_id
            or edit.mode != parent.mode
            or edit.credential_identity_hash != manifest.credential_identity_hash
        ):
            raise HTTPException(
                status_code=409,
                detail="Edit mode or authorized credential does not match the immutable release manifest",
            )
        creator = db.get(PublishingJob, edit.job_id)
        if creator is None or creator.manifest_id != manifest.id:
            raise HTTPException(
                status_code=409, detail="The edit was created for a different release manifest"
            )
        if payload.operation != "reconcile" and (
            edit.state == "blocked" or _edit_has_other_uncertain_job(db, edit, parent)
        ):
            raise HTTPException(
                status_code=409,
                detail="An earlier operation on this edit has an unknown outcome; reconcile it first",
            )
    approval_row = None
    identity = _approval_identity(db, manifest, parent.mode)
    if payload.operation in LIVE_MUTATIONS | {"validate_edit", "reconcile", "discover_tracks"}:
        _fresh_manifest(db, manifest, parent.mode)
        if payload.operation in {
            "upload_aab",
            "sync_listing",
            "upload_image",
            "update_track",
            "validate_edit",
            "commit_edit",
        }:
            _require_state_predecessors(db, payload.operation, edit, manifest, operation_payload)
        if (
            payload.operation in {"update_track", "commit_edit"}
            and manifest.track.casefold() != "internal"
        ):
            raise HTTPException(
                status_code=403,
                detail="Live release operations are restricted to the internal testing track",
            )
        action = APPROVAL_FOR_OPERATION.get(payload.operation, payload.operation)
        commit_confirmation = operation_payload.get("confirm_no_unrelated_pending_changes") is True
        preview = _approval_preview(
            db,
            manifest,
            action,
            parent.mode,
            operation_payload,
            edit_id,
            identity,
            commit_confirmation,
        )
        approval_row = _require_approval(
            db,
            manifest,
            action,
            mode=parent.mode,
            credential_identity_hash=identity,
            operation_payload=operation_payload,
            edit_session_id=edit_id,
            preview=preview,
        )
    if payload.operation == "send_for_review":
        raise HTTPException(
            status_code=422,
            detail="Review submission is a manual Console step, separate from committing an edit",
        )
    if (
        parent.mode == "live"
        and payload.operation == "update_track"
        and operation_payload.get("track", "").casefold() != "internal"
    ):
        raise HTTPException(
            status_code=403, detail="Live track updates are restricted to internal testing"
        )
    raw_key = (idempotency_key or "").strip()
    if len(raw_key) < 8:
        raise HTTPException(
            status_code=422, detail="Operation requires an Idempotency-Key of at least 8 characters"
        )
    request_fp = _canonical(
        {
            "parent": parent.id,
            "operation": payload.operation,
            "payload": operation_payload,
            "mode": parent.mode,
            "manifest": manifest.fingerprint,
            "credential_identity": identity,
        }
    )
    attempt = db.scalar(
        select(ExternalOperationAttempt).where(
            ExternalOperationAttempt.application_id == application_id,
            ExternalOperationAttempt.idempotency_key == raw_key,
        )
    )
    if attempt:
        if attempt.request_fingerprint != request_fp:
            raise HTTPException(
                status_code=409,
                detail="Operation idempotency key was reused with a different request",
            )
        existing = db.get(PublishingJob, attempt.job_id)
        return _job_json(existing)
    operation_job = PublishingJob(
        application_id=application_id,
        manifest_id=parent.manifest_id,
        mode=parent.mode,
        idempotency_key=raw_key,
        operation=payload.operation,
        operation_payload=operation_payload,
        state="queued",
        progress="Queued for the publishing worker",
        deadline_at=datetime.now(UTC)
        + timedelta(seconds=settings.google_play_request_timeout_seconds * 3),
    )
    db.add(operation_job)
    db.flush()
    if payload.operation == "create_edit" and parent.mode == "live":
        connection = _connection(db, application_id)
        changed = db.execute(
            update(GooglePlayConnection)
            .where(
                GooglePlayConnection.id == connection.id,
                GooglePlayConnection.active_edit_job_id.is_(None),
            )
            .values(active_edit_job_id=operation_job.id)
        ).rowcount
        if changed != 1:
            db.rollback()
            raise HTTPException(
                status_code=409,
                detail="Another Play edit is already open or being created for this application",
            )
        taken = db.execute(
            update(GooglePlayPackageLock)
            .where(
                GooglePlayPackageLock.package_name == manifest.package_name,
                GooglePlayPackageLock.credential_identity_hash == identity,
                GooglePlayPackageLock.state == "released",
            )
            .values(
                publishing_job_id=operation_job.id,
                state="held",
                lease_generation=GooglePlayPackageLock.lease_generation + 1,
                updated_at=datetime.now(UTC),
            )
            .execution_options(synchronize_session=False)
        ).rowcount
        existing_lock = db.scalar(
            select(GooglePlayPackageLock.id).where(
                GooglePlayPackageLock.package_name == manifest.package_name,
                GooglePlayPackageLock.credential_identity_hash == identity,
            )
        )
        if not taken and existing_lock:
            db.rollback()
            raise HTTPException(
                status_code=409,
                detail="This package and Google principal already have an active or uncertain Publishing API edit",
            )
        if not taken:
            # A concurrent insert of the same (package, principal) fails on the unique
            # constraint at commit and is reported as a 409 below.
            db.add(
                GooglePlayPackageLock(
                    package_name=manifest.package_name,
                    credential_identity_hash=identity,
                    publishing_job_id=operation_job.id,
                    state="held",
                )
            )
        if not acquire_package_lease(
            db, manifest.package_name, "publishing", operation_job.id, identity
        ):
            db.rollback()
            raise HTTPException(
                status_code=409,
                detail="This Play package is reserved by another browser or API workflow",
            )
    elif edit is not None:
        locked = db.execute(
            update(PlayEditSession)
            .where(PlayEditSession.id == edit.id, PlayEditSession.active_operation_job_id.is_(None))
            .values(active_operation_job_id=operation_job.id)
        ).rowcount
        if locked != 1:
            db.rollback()
            raise HTTPException(
                status_code=409, detail="Another operation already owns this Play edit session"
            )
    if approval_row is not None:
        # Each approval authorizes exactly one operation: consume it atomically.
        consumed = db.execute(
            update(PublishingApproval)
            .where(
                PublishingApproval.id == approval_row.id,
                PublishingApproval.consumed_by_job_id.is_(None),
            )
            .values(consumed_by_job_id=operation_job.id)
            .execution_options(synchronize_session=False)
        ).rowcount
        if consumed != 1:
            db.rollback()
            raise HTTPException(
                status_code=409,
                detail="This approval was already used for another operation; approve again",
            )
    db.add(
        ExternalOperationAttempt(
            application_id=application_id,
            job_id=operation_job.id,
            operation=payload.operation,
            idempotency_key=raw_key,
            request_fingerprint=request_fp,
            state="queued",
        )
    )
    db.add(
        SanitizedAuditLog(
            application_id=application_id,
            actor="authenticated-user",
            action=payload.operation,
            state="queued",
            fingerprint=_manifest(db, application_id, parent.manifest_id).fingerprint,
            details={
                "mode": parent.mode,
                "package_name": _manifest(db, application_id, parent.manifest_id).package_name,
            },
        )
    )
    try:
        db.commit()
        db.refresh(operation_job)
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=409, detail="Concurrent duplicate publishing operation"
        ) from exc
    return _job_json(operation_job)


@router.get("/applications/{application_id}/google-play/jobs/{job_id}/edit")
def get_edit(
    application_id: str, job_id: str, db: Session = Depends(get_db), _: str = Depends(current_user)
) -> dict:
    job = _job(db, application_id, job_id)
    edit = db.scalar(select(PlayEditSession).where(PlayEditSession.job_id == job.id))
    return {
        "edit": {
            "id": edit.id,
            "external_edit_id": edit.edit_id,
            "state": edit.state,
            "expires_at": _iso(edit.expires_at),
        }
        if edit
        else None,
        "job": _job_json(job),
    }


@router.get("/applications/{application_id}/google-play/jobs/{job_id}/tracks")
def list_track_snapshots(
    application_id: str, job_id: str, db: Session = Depends(get_db), _: str = Depends(current_user)
) -> list[dict]:
    job = _job(db, application_id, job_id)
    edit = db.scalar(select(PlayEditSession).where(PlayEditSession.job_id == job.id))
    if not edit:
        raise HTTPException(
            status_code=409, detail="Create an approved edit before discovering tracks"
        )
    return [
        {"track_id": row.track_id, "payload": row.payload, "observed_at": _iso(row.observed_at)}
        for row in db.scalars(
            select(TrackSnapshot)
            .where(TrackSnapshot.edit_session_id == edit.id)
            .order_by(TrackSnapshot.observed_at.desc())
        )
    ]


@router.post("/applications/{application_id}/google-play/jobs/{job_id}/listing-preview")
def preview_listing_sync(
    application_id: str,
    job_id: str,
    locale: str = "en-US",
    db: Session = Depends(get_db),
    _: str = Depends(current_user),
) -> dict:
    job = _job(db, application_id, job_id)
    manifest = _manifest(db, application_id, job.manifest_id)
    edit = db.scalar(select(PlayEditSession).where(PlayEditSession.job_id == job.id))
    if not edit:
        raise HTTPException(
            status_code=409, detail="Create an edit before retrieving existing Play listing data"
        )
    by_locale = {
        item["locale"]: item["id"] for item in (manifest.manifest or {}).get("listing_versions", [])
    }
    local = db.get(StoreListingVersion, by_locale.get(locale, manifest.listing_version_id))
    if not local or local.id not in _manifest_listing_ids(manifest):
        raise HTTPException(status_code=404, detail="Approved listing version is unavailable")
    if job.mode == "dry_run":
        before = {"mode": "dry_run", "message": "Existing listing was not queried"}
    elif job.mode == "mock":
        before = make_publisher("mock", manifest.package_name).get_listing(edit.edit_id, locale)
    else:
        connection = _connection(db, application_id)
        if connection.active_edit_job_id != edit.job_id or edit.mode != "live":
            raise HTTPException(
                status_code=409,
                detail="Listing preview requires the current application-owned live edit",
            )
        publisher = _publisher_with_live_guard(db, connection)
        before = publisher.get_listing(edit.edit_id, locale)
    proposed = (
        local.content
        if locale == local.locale
        else (local.content.get("localization_draft", {}).get(locale) or {})
    )
    after = {
        "title": proposed.get("title"),
        "shortDescription": proposed.get("short_description"),
        "fullDescription": proposed.get("full_description"),
        "releaseNotes": manifest.release_notes.get(locale, ""),
    }
    if not after["title"] or not after["shortDescription"] or not after["fullDescription"]:
        raise HTTPException(
            status_code=409,
            detail="Selected approved listing version does not contain complete content for this locale",
        )
    diff = {
        key: {"before": before.get(key), "after": value}
        for key, value in after.items()
        if before.get(key) != value
    }
    record = ListingSyncRecord(
        edit_session_id=edit.id,
        listing_version_id=local.id,
        locale=locale,
        before_snapshot=_safe_external(before),
        after_snapshot=after,
        state="preview",
    )
    db.add(record)
    db.commit()
    return {
        "id": record.id,
        "locale": locale,
        "diff": diff,
        "mutation_performed": False,
        "before": _safe_external(before),
        "after": after,
        "mode": job.mode,
    }


@router.post("/applications/{application_id}/google-play/jobs/{job_id}/image-preview")
def preview_image_sync(
    application_id: str,
    job_id: str,
    payload: ImagePreviewRequest,
    db: Session = Depends(get_db),
    _: str = Depends(current_user),
) -> dict:
    job = _job(db, application_id, job_id)
    manifest = _manifest(db, application_id, job.manifest_id)
    edit = db.get(PlayEditSession, payload.edit_session_id)
    asset = db.get(AssetVersion, payload.asset_id)
    if (
        not edit
        or edit.application_id != application_id
        or edit.mode != job.mode
        or edit.package_name != manifest.package_name
        or payload.asset_id not in set(manifest.creative_asset_ids or [])
        or not asset
        or asset.application_id != application_id
        or asset.approved_sha256 != asset.sha256
    ):
        raise HTTPException(
            status_code=409,
            detail="Image preview requires an approved asset in this manifest and its exact publishing edit",
        )
    expected_types = {
        "icon": {"icon"},
        "feature-graphic": {"featureGraphic"},
        "phone-screenshot": {"phoneScreenshots"},
        "marketing-screenshot": {"phoneScreenshots"},
        "tablet-screenshot": {"sevenInchScreenshots", "tenInchScreenshots"},
        "actual-gameplay-capture": {
            "phoneScreenshots",
            "sevenInchScreenshots",
            "tenInchScreenshots",
        },
    }
    if payload.image_type not in expected_types.get(asset.kind, set()):
        raise HTTPException(
            status_code=422, detail="Image type does not match the approved asset category"
        )
    from backend.api.routes import _asset_path

    if not _asset_file_valid(asset) or not verify_asset(
        _asset_path(asset).read_bytes(), asset.kind
    )["valid"]:
        raise HTTPException(
            status_code=409, detail="Approved image asset failed integrity or image validation"
        )
    if job.mode == "dry_run":
        before = {"verification_status": "unknown", "images": []}
    elif job.mode == "mock":
        before = {"verification_status": "simulated", "images": []}
    else:
        connection = _connection(db, application_id)
        if (
            connection.active_edit_job_id != edit.job_id
            or connection.package_name != edit.package_name
            or connection.credential_identity_hash != edit.credential_identity_hash
        ):
            raise HTTPException(
                status_code=409,
                detail="Image preview requires the current principal-owned live edit",
            )
        publisher = _publisher_with_live_guard(db, connection)
        before = {
            "verification_status": "verified",
            "images": _safe_external(
                publisher.images(edit.edit_id, payload.locale, payload.image_type)
            ),
        }
    current_images = list(before["images"])
    if before["verification_status"] != "unknown" and payload.ordering_index != len(current_images):
        raise HTTPException(
            status_code=409,
            detail="Images are appended in order; select the next available position shown in this preview",
        )
    after = {
        "images": current_images
        + [
            {
                "asset_id": asset.id,
                "sha256": asset.sha256,
                "locale": payload.locale,
                "image_type": payload.image_type,
                "ordering_index": payload.ordering_index,
            }
        ],
        "ordering": "append",
        "existing_images_deleted": False,
    }
    record = ImageUploadRecord(
        edit_session_id=edit.id,
        asset_version_id=asset.id,
        locale=payload.locale,
        image_type=payload.image_type,
        ordering_index=payload.ordering_index,
        before_snapshot=before,
        after_snapshot=after,
        state="preview",
    )
    db.add(record)
    db.commit()
    db.refresh(record)
    return {
        "id": record.id,
        "before": before,
        "after": after,
        "mutation_performed": False,
        "mode": job.mode,
        "verification_status": before["verification_status"],
    }


@router.get("/applications/{application_id}/google-play/jobs/{job_id}/history")
def external_operation_history(
    application_id: str, job_id: str, db: Session = Depends(get_db), _: str = Depends(current_user)
) -> list[dict]:
    parent = _job(db, application_id, job_id)
    related_job_ids = select(PublishingJob.id).where(
        PublishingJob.application_id == application_id,
        PublishingJob.manifest_id == parent.manifest_id,
    )
    return [
        {
            "operation": item.operation,
            "state": item.state,
            "error_code": item.error_code,
            "response": _safe_external(item.response_summary),
            "created_at": _iso(item.created_at),
        }
        for item in db.scalars(
            select(ExternalOperationAttempt)
            .where(
                ExternalOperationAttempt.application_id == application_id,
                ExternalOperationAttempt.job_id.in_(related_job_ids),
            )
            .order_by(ExternalOperationAttempt.created_at)
        )
    ]


@router.get("/applications/{application_id}/google-play/audit")
def publishing_audit(
    application_id: str, db: Session = Depends(get_db), _: str = Depends(current_user)
) -> dict:
    _application(db, application_id)
    entries = list(
        db.scalars(
            select(SanitizedAuditLog)
            .where(SanitizedAuditLog.application_id == application_id)
            .order_by(SanitizedAuditLog.created_at.desc())
            .limit(200)
        )
    )
    return {
        "application_id": application_id,
        "entries": [
            {
                "actor": row.actor,
                "action": row.action,
                "state": row.state,
                "fingerprint": row.fingerprint,
                "details": _safe_external(row.details),
                "created_at": _iso(row.created_at),
            }
            for row in entries
        ],
    }


@router.post(
    "/applications/{application_id}/google-play/manifests/{manifest_id}/manual-reconciliation"
)
def manual_reconcile_publishing(
    application_id: str,
    manifest_id: str,
    payload: ManualReconciliationRequest,
    db: Session = Depends(get_db),
    user: str = Depends(current_user),
) -> dict:
    """Persist an explicit developer observation; model interpretation cannot release a lock."""
    manifest = _manifest(db, application_id, manifest_id)
    if (
        payload.package_name != manifest.package_name
        or payload.manifest_fingerprint != manifest.fingerprint
    ):
        raise HTTPException(
            status_code=409,
            detail="Reconciliation evidence does not match the exact release package and manifest fingerprint",
        )
    job = _job(db, application_id, payload.publishing_job_id)
    if (
        job.manifest_id != manifest.id
        or job.mode != "live"
        or job.state not in {"unknown", "blocked"}
    ):
        raise HTTPException(
            status_code=409,
            detail="Only an uncertain live operation for this immutable release can be reconciled manually",
        )
    if not payload.developer_confirmed:
        raise HTTPException(status_code=422, detail="Developer confirmation is required")
    evidence_note = redact_secrets(payload.evidence_note.strip())
    if len(evidence_note) < 20 or contains_secret_material(evidence_note):
        raise HTTPException(
            status_code=422,
            detail="Provide a redacted evidence summary without credentials or authentication material",
        )
    if payload.observed_status == "release_present" and (
        job.operation not in {"commit_edit", "reconcile"}
        or payload.observed_track != manifest.track
        or payload.observed_version_code != manifest.version_code
    ):
        raise HTTPException(
            status_code=409,
            detail="A release-present observation must match this commit operation, target track, and version code",
        )
    if payload.observed_status != "unresolved" and not payload.confirm_package_lock_release:
        raise HTTPException(
            status_code=422,
            detail="Confirm that releasing this package lock is safe after reviewing the exact external state",
        )
    evidence_rows = []
    for evidence_id in payload.evidence_ids:
        evidence = db.get(BrowserPageEvidence, evidence_id)
        session = db.get(BrowserSession, evidence.session_id) if evidence else None
        if (
            not evidence
            or evidence.application_id != application_id
            or not session
            or session.package_name != manifest.package_name
        ):
            raise HTTPException(
                status_code=422,
                detail="Evidence must come from a recorded, redacted browser session for this application and package",
            )
        evidence_rows.append(evidence)
    record = ReconciliationRecord(
        application_id=application_id,
        manifest_id=manifest.id,
        source_job_id=job.id,
        package_name=manifest.package_name,
        manifest_fingerprint=manifest.fingerprint,
        observed_track=payload.observed_track,
        observed_version_code=payload.observed_version_code,
        observed_status=payload.observed_status,
        evidence_note=evidence_note,
        evidence_ids=[item.id for item in evidence_rows],
        developer_confirmed=True,
        lock_released=payload.observed_status != "unresolved",
        confirmed_by=user,
        confirmed_at=datetime.now(UTC),
    )
    db.add(record)
    if payload.observed_status == "release_present":
        job.state, job.error_code = "completed", None
        job.progress = "Developer manually verified the exact release in Play Console"
    elif payload.observed_status == "no_change_confirmed":
        job.state, job.error_code = "failed", "manual_reconciliation_confirmed_no_change"
        job.progress = "Developer verified no matching mutation remains; a fresh operation approval is required before retry"
    else:
        job.state, job.error_code = "unknown", "manual_reconciliation_unresolved"
        job.progress = (
            "Developer review did not establish the external outcome; package remains blocked"
        )
    edit = _edit_for_job(db, job)
    # Locks are owned by the create_edit job, not by the operation being reconciled.
    lock_owner_id = edit.job_id if edit else job.id
    for attempt in db.scalars(
        select(ExternalOperationAttempt).where(ExternalOperationAttempt.job_id == job.id)
    ):
        attempt.state = (
            "manual_reconciled" if payload.observed_status != "unresolved" else "unknown"
        )
        attempt.error_code = job.error_code
    db.flush()
    sibling_uncertain = _edit_has_other_uncertain_job(db, edit, job) if edit else False
    edit_closed = edit is None or job.operation in EDIT_TERMINAL_OPERATIONS
    if payload.observed_status == "unresolved" or sibling_uncertain:
        _release_package_lock(db, lock_owner_id, blocked=True)
        if edit:
            edit.state = "blocked"
    elif edit_closed:
        if edit:
            edit.state = (
                "committed_manually_verified"
                if payload.observed_status == "release_present"
                else "manually_reconciled_no_change"
            )
        connection = db.scalar(
            select(GooglePlayConnection).where(
                GooglePlayConnection.application_id == application_id
            )
        )
        if connection and connection.active_edit_job_id == lock_owner_id:
            connection.active_edit_job_id = None
        _release_package_lock(db, lock_owner_id)
    else:
        # A mid-edit operation confirmed as not applied: the edit stays open and owned.
        _restore_held_package_lock(db, lock_owner_id)
        edit.state = "open"
    if edit:
        edit.last_reconciled_at = datetime.now(UTC)
        if edit.active_operation_job_id == job.id:
            edit.active_operation_job_id = None
    record.lock_released = (
        payload.observed_status != "unresolved" and not sibling_uncertain and edit_closed
    )
    db.add(
        SanitizedAuditLog(
            application_id=application_id,
            actor=user,
            action="manual_play_reconciliation",
            state=payload.observed_status,
            fingerprint=manifest.fingerprint,
            details={
                "package_name": manifest.package_name,
                "job_id": job.id,
                "evidence_ids": [item.id for item in evidence_rows],
                "package_lock_released": record.lock_released,
            },
        )
    )
    db.commit()
    return {
        "id": record.id,
        "manifest_id": manifest.id,
        "manifest_fingerprint": manifest.fingerprint,
        "publishing_job_id": job.id,
        "observed_status": record.observed_status,
        "lock_released": record.lock_released,
        "state": job.state,
        "confirmed_by": user,
        "confirmed_at": _iso(record.confirmed_at),
    }


def execute_publishing_operation(db: Session, job: PublishingJob, manifest: ReleaseManifest):
    """Worker-only adapter for one durable, approval-checked request."""
    operation, payload = job.operation, job.operation_payload or {}
    if job.cancel_requested:
        job.state, job.progress = "cancelled", "Cancelled before external operation"
        return
    connection = db.scalar(
        select(GooglePlayConnection).where(
            GooglePlayConnection.application_id == job.application_id
        )
    )
    if job.mode != manifest.execution_mode:
        raise GooglePlayError(
            "execution_mode_mismatch", "Job mode does not match the immutable release manifest."
        )
    _validate_operation_payload(operation, payload)
    _fresh_manifest(db, manifest, job.mode)
    if operation in LIVE_MUTATIONS | {"validate_edit", "reconcile", "discover_tracks"}:
        identity = _approval_identity(db, manifest, job.mode)
        edit_session_id = payload.get("edit_session_id")
        action = APPROVAL_FOR_OPERATION.get(operation, operation)
        preview = _approval_preview(
            db,
            manifest,
            action,
            job.mode,
            payload,
            edit_session_id,
            identity,
            payload.get("confirm_no_unrelated_pending_changes") is True,
        )
        _require_approval(
            db,
            manifest,
            action,
            mode=job.mode,
            credential_identity_hash=identity,
            operation_payload=payload,
            edit_session_id=edit_session_id,
            preview=preview,
            job_id=job.id,
        )
    if job.mode == "live" and manifest.track.casefold() != "internal":
        raise GooglePlayError(
            "non_internal_track", "Live publishing is restricted to the internal testing track."
        )
    if (
        job.mode == "live"
        and operation == "update_track"
        and payload.get("track", "").casefold() != "internal"
    ):
        raise GooglePlayError(
            "non_internal_track", "Live track updates are restricted to internal testing."
        )
    if job.mode == "live":
        if operation in LIVE_MUTATIONS:
            lease = db.get(PlayConsolePackageLease, manifest.package_name)
            expected_owner_id = job.id
            if operation != "create_edit":
                edit = db.get(PlayEditSession, payload.get("edit_session_id"))
                if not edit:
                    raise GooglePlayError(
                        "edit_missing",
                        "The selected publishing edit does not belong to this application.",
                    )
                expected_owner_id = edit.job_id
            if (
                not lease
                or lease.state != "held"
                or lease.owner_kind != "publishing"
                or lease.owner_id != expected_owner_id
                or lease.account_identity_hash != manifest.credential_identity_hash
            ):
                raise GooglePlayError(
                    "package_lease_conflict",
                    "A verified Publishing API package lease is required before a live mutation.",
                )
        if not connection or connection.mode != "live" or connection.status != "verified":
            raise GooglePlayError(
                "connection_not_verified", "A verified Google Play connection is required."
            )
        publisher = _publisher_with_live_guard(db, connection, manifest, job)
    else:
        # mock and dry_run both use the local simulated adapter; dry_run never sends.
        publisher = make_publisher("mock", manifest.package_name)
    if not publisher:
        job.state, job.progress = "failed", "No Publishing API adapter is configured"
        job.error_code = "mode_unavailable"
        return
    if operation == "create_edit":
        if job.mode == "live" and (not connection or connection.active_edit_job_id != job.id):
            raise GooglePlayError(
                "edit_lock_lost", "This application does not own the exclusive active edit slot."
            )
        data = publisher.create_edit()
        result = data
        external_edit_id = data.get("id") or data.get("editId")
        if not isinstance(external_edit_id, str) or not external_edit_id:
            raise GooglePlayError(
                "edit_identifier_missing",
                "Google Play did not return a usable edit identifier.",
                outcome_unknown=not publisher.simulated,
            )
        session = PlayEditSession(
            application_id=job.application_id,
            job_id=job.id,
            package_name=manifest.package_name,
            edit_id=external_edit_id,
            mode=job.mode,
            credential_identity_hash=manifest.credential_identity_hash,
            state="open",
            expires_at=_edit_expiry(data),
        )
        db.add(session)
        db.flush()
        # The external edit ID is committed before any discovery read or other DB work.
        db.commit()
        job = db.get(PublishingJob, job.id)
        session = db.get(PlayEditSession, session.id)
        discovery_warning = None
        try:
            tracks = publisher.tracks(session.edit_id)
            for item in tracks:
                track_id = item.get("track")
                if track_id:
                    db.add(
                        TrackSnapshot(
                            application_id=job.application_id,
                            edit_session_id=session.id,
                            track_id=track_id,
                            payload=_safe_external(item),
                        )
                    )
        except GooglePlayError as exc:
            discovery_warning = exc.code
        if discovery_warning:
            job.progress = (
                "Edit identifier persisted; track discovery failed and can be retried safely"
            )
            job.error_code = "track_discovery_failed"
        else:
            job.progress = (
                "Google Play edit created and tracks discovered"
                if not publisher.simulated
                else "Simulated edit created; no Google API request was made"
            )
    elif operation in {
        "validate_edit",
        "discover_tracks",
        "abandon_edit",
        "upload_aab",
        "sync_listing",
        "upload_image",
        "update_track",
        "commit_edit",
        "reconcile",
    }:
        edit_id = payload.get("edit_session_id")
        edit = db.get(PlayEditSession, edit_id) if edit_id else None
        creator = db.get(PublishingJob, edit.job_id) if edit else None
        if (
            not edit
            or edit.application_id != job.application_id
            or not creator
            or creator.manifest_id != manifest.id
            or edit.package_name != manifest.package_name
        ):
            raise GooglePlayError(
                "edit_missing", "The selected publishing edit does not belong to this application."
            )
        if (
            edit.mode != job.mode
            or edit.credential_identity_hash != manifest.credential_identity_hash
        ):
            raise GooglePlayError(
                "edit_mode_or_principal_mismatch",
                "The edit belongs to a different execution mode or Google principal.",
            )
        if edit.state in {
            "abandoned",
            "committed",
            "simulated_committed",
            "expired",
            "blocked",
        } and operation not in {"reconcile"}:
            raise GooglePlayError("edit_not_open", "The selected edit is no longer open.")
        if operation in {
            "upload_aab",
            "sync_listing",
            "upload_image",
            "update_track",
            "validate_edit",
            "commit_edit",
        }:
            _require_state_predecessors(db, operation, edit, manifest, payload)
        if (
            _utc(edit.expires_at)
            and _utc(edit.expires_at) <= datetime.now(UTC)
            and operation not in {"reconcile", "abandon_edit"}
        ):
            edit.state = "expired"
            if connection and connection.active_edit_job_id == edit.job_id:
                connection.active_edit_job_id = None
            _release_package_lock(db, edit.job_id)
            job.state, job.error_code = "failed", "edit_expired"
            job.progress = (
                "The Google Play edit expired; prepare a fresh edit after reviewing external state"
            )
            return
        if operation == "validate_edit":
            result = publisher.validate_edit(edit.edit_id)
            edit.content_fingerprint = _edit_content_fingerprint(db, edit)
            edit.validated_fingerprint = edit.content_fingerprint
            edit.state = "validated"
            job.progress = "Edit validation completed; Google validation does not equal Play review or approval"
        elif operation == "discover_tracks":
            result = {"tracks": publisher.tracks(edit.edit_id)}
            for item in result["tracks"]:
                track_id = item.get("track")
                if track_id:
                    db.merge(
                        TrackSnapshot(
                            application_id=job.application_id,
                            edit_session_id=edit.id,
                            track_id=track_id,
                            payload=_safe_external(item),
                        )
                    )
            job.progress = "Track discovery completed"
        elif operation == "abandon_edit":
            if edit.state not in {"open", "validated"}:
                raise GooglePlayError("edit_not_open", "Only an open Play edit can be abandoned.")
            result = publisher.delete_edit(edit.edit_id)
            edit.state = "abandoned"
            if connection and connection.active_edit_job_id == edit.job_id:
                connection.active_edit_job_id = None
            _release_package_lock(db, edit.job_id)
            job.progress = "Edit abandoned"
        elif operation == "upload_aab":
            artifact = db.get(BuildArtifact, manifest.artifact_id)
            build = db.get(BuildJob, artifact.job_id) if artifact else None
            if not artifact:
                raise GooglePlayError("artifact_missing", "The manifest AAB record is missing.")
            path = verified_path(
                Path(settings.build_artifact_dir), artifact.relative_path, artifact.sha256
            )
            if (
                not build
                or not path.is_file()
                # Streamed: an AAB can be several hundred MiB.
                or sha256_file(path) != manifest.artifact_sha256
            ):
                raise GooglePlayError(
                    "artifact_integrity", "Selected AAB failed an independent checksum check."
                )
            expected_version = manifest.version_code
            try:
                version_conflict = any(
                    int(item.get("versionCode", -1)) == expected_version
                    for item in publisher.bundles(edit.edit_id)
                )
            except (TypeError, ValueError) as exc:
                raise GooglePlayError(
                    "bundle_history_invalid",
                    "Google Play bundle history contains an invalid version and cannot be safely compared.",
                ) from exc
            if version_conflict:
                raise GooglePlayError(
                    "version_conflict",
                    "The selected version code already exists in this Google Play application.",
                )
            result = publisher.upload_bundle(edit.edit_id, path)
            if not publisher.simulated and (
                int(result.get("versionCode", -1)) != expected_version
                or str(result.get("sha256", "")).casefold() != manifest.artifact_sha256.casefold()
            ):
                raise GooglePlayError(
                    "upload_metadata_mismatch",
                    "Google Play returned bundle metadata that did not match the approved manifest.",
                    outcome_unknown=True,
                )
            db.add(
                BundleUploadRecord(
                    edit_session_id=edit.id,
                    artifact_sha256=manifest.artifact_sha256,
                    version_code=expected_version,
                    state="simulated" if publisher.simulated else "uploaded",
                    external_sha256=result.get("sha256"),
                    external_sha1=result.get("sha1"),
                )
            )
            edit.validated_fingerprint, edit.content_fingerprint, edit.state = None, None, "open"
            job.progress = (
                "Simulated AAB upload; no file left this machine"
                if publisher.simulated
                else "AAB uploaded to the Google Play edit"
            )
        elif operation == "sync_listing":
            preview_id = payload.get("preview_id")
            preview = db.get(ListingSyncRecord, preview_id) if preview_id else None
            if (
                not preview
                or preview.edit_session_id != edit.id
                or preview.listing_version_id not in _manifest_listing_ids(manifest)
            ):
                raise GooglePlayError(
                    "preview_missing", "A matching listing diff preview is required."
                )
            current_listing = _safe_external(publisher.get_listing(edit.edit_id, preview.locale))
            if _canonical(current_listing) != _canonical(preview.before_snapshot):
                raise GooglePlayError(
                    "listing_preview_stale",
                    "Existing Play listing changed after approval; prepare a new before/after preview.",
                )
            result = publisher.update_listing(
                edit.edit_id,
                preview.locale,
                {
                    "title": preview.after_snapshot["title"],
                    "shortDescription": preview.after_snapshot["shortDescription"],
                    "fullDescription": preview.after_snapshot["fullDescription"],
                },
            )
            preview.state = "simulated" if publisher.simulated else "applied"
            edit.validated_fingerprint, edit.content_fingerprint, edit.state = None, None, "open"
            job.progress = (
                "Simulated listing update"
                if publisher.simulated
                else "Listing fields updated in the Play edit"
            )
        elif operation == "upload_image":
            asset = db.get(AssetVersion, payload.get("asset_id"))
            image_preview = db.get(ImageUploadRecord, payload.get("preview_id"))
            if (
                not asset
                or asset.id not in set(manifest.creative_asset_ids or [])
                or asset.application_id != job.application_id
                or asset.approved_sha256 != asset.sha256
                or not image_preview
                or image_preview.edit_session_id != edit.id
                or image_preview.asset_version_id != asset.id
                or image_preview.state != "preview"
                or image_preview.locale != payload.get("locale")
                or image_preview.image_type != payload.get("image_type")
                or image_preview.ordering_index != payload.get("ordering_index")
            ):
                raise GooglePlayError(
                    "asset_not_approved",
                    "Selected store asset does not have current application-scoped approval.",
                )
            allowed_image_types = {
                "icon": {"icon"},
                "feature-graphic": {"featureGraphic"},
                "phone-screenshot": {"phoneScreenshots"},
                "marketing-screenshot": {"phoneScreenshots"},
                "tablet-screenshot": {"sevenInchScreenshots", "tenInchScreenshots"},
                "actual-gameplay-capture": {
                    "phoneScreenshots",
                    "sevenInchScreenshots",
                    "tenInchScreenshots",
                },
            }
            if payload.get("image_type") not in IMAGE_TYPES or payload.get(
                "image_type"
            ) not in allowed_image_types.get(asset.kind, set()):
                raise GooglePlayError("image_type", "Unsupported Google Play image type.")
            from backend.api.routes import _asset_path

            try:
                asset_path = _asset_path(asset)
            except (HTTPException, RuntimeError):
                asset_path = None
            if asset_path is None or not asset_path.is_file():
                raise GooglePlayError(
                    "asset_integrity", "Store asset is missing or outside immutable storage."
                )
            asset_data = asset_path.read_bytes()
            if hashlib.sha256(asset_data).hexdigest() != asset.sha256:
                raise GooglePlayError("asset_integrity", "Store asset failed SHA-256 verification.")
            if (
                len(asset_data) > 12 * 1024 * 1024
                or not verify_asset(asset_data, asset.kind)["valid"]
            ):
                raise GooglePlayError(
                    "asset_validation",
                    "Store image does not meet the checked type dimensions, format, transparency, and size rules.",
                )
            if not publisher.simulated:
                current_images = _safe_external(
                    publisher.images(edit.edit_id, payload["locale"], payload["image_type"])
                )
                expected_images = image_preview.before_snapshot.get("images")
                if image_preview.before_snapshot.get(
                    "verification_status"
                ) != "verified" or _canonical(current_images) != _canonical(expected_images):
                    raise GooglePlayError(
                        "image_preview_stale",
                        "Google Play image state changed after approval; prepare a new exact synchronization preview.",
                    )
            result = publisher.upload_image(
                edit.edit_id, payload.get("locale", "en-US"), payload["image_type"], asset_path
            )
            image_preview.state = "simulated" if publisher.simulated else "uploaded"
            image_preview.external_response = _safe_external(result)
            edit.validated_fingerprint, edit.content_fingerprint, edit.state = None, None, "open"
            job.progress = (
                "Simulated image upload" if publisher.simulated else "Store image uploaded to edit"
            )
        elif operation == "update_track":
            track_id = payload.get("track")
            discovered = db.scalar(
                select(TrackSnapshot.id).where(
                    TrackSnapshot.edit_session_id == edit.id, TrackSnapshot.track_id == track_id
                )
            )
            if not discovered or track_id != manifest.track:
                raise GooglePlayError(
                    "track_unknown",
                    "Track identifier must be discovered from this app's Play Console edit.",
                )
            if track_id.casefold() == "production":
                raise GooglePlayError(
                    "production_disabled", "Production track changes are disabled."
                )
            state = manifest.intended_status
            if state not in TRACK_PUBLICATION_STATUSES:
                raise GooglePlayError("release_state", "Unsupported release state.")
            release = {
                "name": f"PlayPublish {manifest.version_name}",
                "versionCodes": [manifest.version_code],
                "status": state,
                "releaseNotes": [
                    {"language": locale, "text": note}
                    for locale, note in manifest.release_notes.items()
                ],
            }
            if manifest.manifest.get("rollout_fraction") is not None:
                release["userFraction"] = manifest.manifest["rollout_fraction"]
            snapshot = db.scalar(
                select(TrackSnapshot)
                .where(TrackSnapshot.edit_session_id == edit.id, TrackSnapshot.track_id == track_id)
                .order_by(TrackSnapshot.observed_at.desc(), TrackSnapshot.id.desc())
                .limit(1)
            )
            if snapshot is None:
                raise GooglePlayError(
                    "track_snapshot_missing",
                    "Existing track state is unknown; refusing to replace its release collection.",
                )
            old_payload = snapshot.payload or {}
            current_track_rows = publisher.tracks(edit.edit_id)
            current_track = next(
                (item for item in current_track_rows if item.get("track") == track_id), None
            )
            if current_track is None or _canonical(_safe_external(current_track)) != _canonical(
                old_payload
            ):
                raise GooglePlayError(
                    "track_preview_stale",
                    "Existing Play track changed after approval; rediscover and approve a fresh before/after track preview.",
                )
            old_releases = list(old_payload.get("releases") or [])
            if any(
                manifest.version_code in [int(code) for code in item.get("versionCodes", [])]
                for item in old_releases
                if isinstance(item, dict)
            ):
                raise GooglePlayError(
                    "version_conflict", "The target track already contains this version code."
                )
            merged_track = {
                key: value for key, value in old_payload.items() if key not in {"simulated"}
            }
            merged_track["track"] = track_id
            merged_track["releases"] = old_releases + [release]
            result = publisher.update_track(edit.edit_id, track_id, merged_track)
            db.add(
                TrackSnapshot(
                    application_id=job.application_id,
                    edit_session_id=edit.id,
                    track_id=track_id,
                    payload=_safe_external(result),
                )
            )
            edit.validated_fingerprint, edit.content_fingerprint, edit.state = None, None, "open"
            job.progress = (
                "Simulated track update"
                if publisher.simulated
                else "Release assigned to the discovered non-production track"
            )
        elif operation == "commit_edit":
            if edit.state != "validated":
                raise GooglePlayError(
                    "edit_not_validated", "This exact current Play edit has not passed validation."
                )
            if manifest.track.casefold() == "production":
                raise GooglePlayError(
                    "production_disabled", "Production commits are disabled in Phase 7."
                )
            if payload.get("confirm_no_unrelated_pending_changes") is not True:
                raise GooglePlayError(
                    "owner_confirmation_required",
                    "Commit requires owner confirmation about unrelated Console changes.",
                )
            _require_state_predecessors(db, operation, edit, manifest)
            uploaded = db.scalar(
                select(BundleUploadRecord.id).where(
                    BundleUploadRecord.edit_session_id == edit.id,
                    BundleUploadRecord.artifact_sha256 == manifest.artifact_sha256,
                    BundleUploadRecord.state == ("uploaded" if job.mode == "live" else "simulated"),
                )
            )
            if not uploaded:
                raise GooglePlayError(
                    "bundle_not_uploaded",
                    "Commit is blocked until this manifest's AAB is uploaded or simulated in the selected edit.",
                )
            result = publisher.commit_edit(edit.edit_id, changes_not_sent_for_review=True)
            edit.state = (
                "simulated_committed" if publisher.simulated else "committed_unsent_for_review"
            )
            if connection and connection.active_edit_job_id == edit.job_id:
                connection.active_edit_job_id = None
            _release_package_lock(db, edit.job_id)
            job.progress = (
                "Simulated commit; no changes were sent"
                if publisher.simulated
                else "Edit committed without sending for review; review submission remains a manual Console step"
            )
        else:
            if publisher.simulated:
                result = {
                    "edit_id": edit.edit_id,
                    "manifest_fingerprint": manifest.fingerprint,
                    "required_operations": sorted(manifest.required_operations or []),
                    "observed_operations": sorted(_completed_edit_operations(db, edit)),
                    "state": edit.state,
                    "simulated": True,
                }
                edit.last_reconciled_at = datetime.now(UTC)
                job.progress = "Mock reconciliation completed; no Google request was made"
            elif operation == "reconcile":
                result = publisher.reconcile_track(manifest.track)
                result = _safe_external(result)
                expected_codes = {manifest.version_code}
                observed_codes = {
                    int(code)
                    for release in result.get("releases", [])
                    for code in release.get("versionCodes", [])
                    if str(code).isdigit()
                }
                result["track_version_matches"] = bool(expected_codes & observed_codes)
                result["listing_state"] = (
                    "unknown (no read-only listing endpoint is available outside an edit)"
                )
                if result["track_version_matches"] and result.get("listing_state") == "known":
                    edit.state, job.state = "committed_unsent_for_review", "completed"
                    _release_package_lock(db, edit.job_id)
                else:
                    edit.state, job.state = "blocked", "unknown"
                    job.error_code = "external_state_incomplete"
                    job.progress = "Track state was compared, but listing state cannot be established without risking invalidation of another active edit; manual Console reconciliation is required"
                    _release_package_lock(db, edit.job_id, blocked=True)
                edit.last_reconciled_at = datetime.now(UTC)
            else:
                result = publisher.get_edit(edit.edit_id)
                edit.expires_at = _edit_expiry(result)
                job.progress = (
                    "External edit state retrieved; this alone does not establish commit outcome"
                )
        if not publisher.simulated:
            edit.last_reconciled_at = datetime.now(UTC)
    else:
        raise GooglePlayError("unsupported_operation", "Unsupported publishing operation.")
    attempts = list(
        db.scalars(
            select(ExternalOperationAttempt).where(ExternalOperationAttempt.job_id == job.id)
        )
    )
    for attempt in attempts:
        attempt.state = (
            "unknown"
            if job.state == "unknown"
            else "simulated"
            if publisher.simulated
            else "completed"
        )
        attempt.response_summary = _safe_external(
            result
            if operation != "create_edit"
            else {"id": result.get("id"), "simulated": publisher.simulated}
        )
    if job.state in {"queued", "running"}:
        job.state = "completed"
    job.updated_at = datetime.now(UTC)
