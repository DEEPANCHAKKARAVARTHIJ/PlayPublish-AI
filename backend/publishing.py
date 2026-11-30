"""Approval-bound Google Play Publishing API v3 workflows."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.api.auth import current_user
from backend.builds.artifacts import belongs_to_build, verified_path
from backend.compliance import _current_report_fingerprint
from backend.creative_assets import verify_asset
from backend.database.db import get_db
from backend.database.models import (
    AnalysisReport,
    Application,
    AssetApproval,
    AssetValidationFinding,
    AssetVersion,
    BuildArtifact,
    BuildJob,
    BundleUploadRecord,
    ComplianceApproval,
    ComplianceReport,
    ExternalOperationAttempt,
    GooglePlayConnection,
    ImageUploadRecord,
    ListingSyncRecord,
    PlayEditSession,
    PublishingApproval,
    PublishingJob,
    ReleaseManifest,
    SanitizedAuditLog,
    SigningProfile,
    StoreListingApproval,
    StoreListingVersion,
    TrackSnapshot,
)
from backend.google_play import GooglePlayApiClient, GooglePlayError, make_publisher
from backend.security.secrets import contains_secret_material, redact_secrets
from backend.settings import settings

router = APIRouter()
TRACK_PUBLICATION_STATUSES = {"draft", "inProgress", "halted", "completed"}
IMAGE_TYPES = {"icon", "featureGraphic", "phoneScreenshots", "sevenInchScreenshots", "tenInchScreenshots", "tvScreenshots", "wearScreenshots"}
APPROVAL_ACTIONS = {"create_edit", "upload_aab", "listing_update", "image_upload", "track_update",
                    "abandon_edit", "commit_edit", "send_for_review", "production_rollout"}
LIVE_MUTATIONS = {"create_edit", "upload_aab", "sync_listing", "upload_image", "update_track",
                  "abandon_edit", "commit_edit", "send_for_review", "production_rollout"}
APPROVAL_FOR_OPERATION = {"sync_listing": "listing_update", "upload_image": "image_upload", "update_track": "track_update"}


class ConnectionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    package_name: str = Field(min_length=3, max_length=255, pattern=r"^[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+$")
    mode: str = Field(default="mock", pattern="^(mock|dry_run|live)$")
    credential_reference: str | None = Field(default=None, pattern="^(application_default_credentials|service_account_file_env)$")


class ManifestRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    artifact_id: str = Field(min_length=1, max_length=36)
    analysis_report_id: str = Field(min_length=1, max_length=36)
    listing_version_id: str = Field(min_length=1, max_length=36)
    compliance_report_id: str = Field(min_length=1, max_length=36)
    creative_asset_ids: list[str] = Field(default_factory=list, max_length=30)
    track: str = Field(min_length=1, max_length=120)
    release_notes: dict[str, str] = Field(default_factory=dict, max_length=30)
    intended_status: str = Field(default="draft", pattern="^(draft|inProgress|completed)$")
    rollout_fraction: float | None = Field(default=None, ge=0.05, le=1.0)


class ApprovalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: str = Field(min_length=3, max_length=64)
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    acknowledge_action: bool


class JobRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: str = Field(pattern="^(mock|dry_run|live)$")


class OperationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation: str = Field(min_length=3, max_length=64)
    payload: dict = Field(default_factory=dict, max_length=40)


def _application(db: Session, application_id: str) -> Application:
    row = db.get(Application, application_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Application not found")
    return row


def _connection(db: Session, application_id: str) -> GooglePlayConnection:
    row = db.scalar(select(GooglePlayConnection).where(GooglePlayConnection.application_id == application_id))
    if row is None:
        raise HTTPException(status_code=404, detail="Google Play connection is not configured")
    return row


def _manifest(db: Session, application_id: str, manifest_id: str) -> ReleaseManifest:
    row = db.scalar(select(ReleaseManifest).where(ReleaseManifest.application_id == application_id, ReleaseManifest.id == manifest_id))
    if row is None:
        raise HTTPException(status_code=404, detail="Release manifest not found")
    return row


def _job(db: Session, application_id: str, job_id: str) -> PublishingJob:
    row = db.scalar(select(PublishingJob).where(PublishingJob.application_id == application_id, PublishingJob.id == job_id))
    if row is None:
        raise HTTPException(status_code=404, detail="Publishing job not found")
    return row


def _canonical(value: object) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _approval_fingerprint(manifest: ReleaseManifest, action: str) -> str:
    return _canonical({"manifest": manifest.fingerprint, "action": action, "package": manifest.package_name, "track": manifest.track})


def _edit_expiry(data: dict) -> datetime | None:
    try:
        seconds = int(data.get("expiryTimeSeconds"))
        return datetime.fromtimestamp(seconds, UTC) if seconds > 0 else None
    except (TypeError, ValueError, OSError):
        return None


def _require_approval(db: Session, manifest: ReleaseManifest, action: str) -> None:
    expected = _approval_fingerprint(manifest, action)
    row = db.scalar(select(PublishingApproval).where(PublishingApproval.manifest_id == manifest.id,
        PublishingApproval.action == action, PublishingApproval.fingerprint == expected))
    if row is None:
        raise HTTPException(status_code=409, detail=f"Fresh approval for {action} is required for this exact package, release and destination")


def _safe_external(value):
    if isinstance(value, dict):
        return {str(key)[:100]: _safe_external(item) for key, item in value.items() if str(key).casefold() not in {"token", "access_token", "refresh_token", "private_key", "client_secret"}}
    if isinstance(value, list):
        return [_safe_external(item) for item in value[:200]]
    if isinstance(value, str):
        return redact_secrets(value, limit=4000)
    return value


def _listed_field(summary: dict, field: str) -> object:
    value = summary.get(field)
    if isinstance(value, dict):
        return value.get("value")
    return value


def _manifest_ready(db: Session, app: Application, payload: ManifestRequest, mode: str) -> tuple[dict, list[AssetVersion]]:
    artifact = db.get(BuildArtifact, payload.artifact_id)
    analysis = db.get(AnalysisReport, payload.analysis_report_id)
    listing = db.get(StoreListingVersion, payload.listing_version_id)
    compliance = db.get(ComplianceReport, payload.compliance_report_id)
    if not all((artifact, analysis, listing, compliance)):
        raise HTTPException(status_code=404, detail="Manifest evidence record was not found")
    build = db.get(BuildJob, artifact.job_id)
    if not build or build.application_id != app.id or not belongs_to_build(artifact.relative_path, app.id, build.id, artifact.sha256):
        raise HTTPException(status_code=409, detail="Selected artifact is not bound to a completed build for this application")
    if not (analysis.application_id == listing.application_id == compliance.application_id == app.id):
        raise HTTPException(status_code=409, detail="Release evidence belongs to a different application")
    if not (build.commit_sha == analysis.commit_sha == listing.source_commit_sha == compliance.commit_sha):
        raise HTTPException(status_code=409, detail="Artifact, analysis, listing and compliance must all refer to the same exact commit SHA")
    if listing.analysis_report_id != analysis.id or compliance.analysis_report_id != analysis.id:
        raise HTTPException(status_code=409, detail="Listing and compliance evidence must reference the selected analysis report")
    if artifact.artifact_type != "aab" or build.status != "completed" or not build.sign_release:
        raise HTTPException(status_code=409, detail="Release manifest requires a completed, release-signed AAB build")
    if not listing.approved_at or not listing.provenance_verified:
        raise HTTPException(status_code=409, detail="A locally approved listing version with verified provenance is required")
    listing_approval = db.scalar(select(StoreListingApproval).where(StoreListingApproval.version_id == listing.id))
    listing_digest = _canonical(listing.content)
    if not listing_approval or listing_approval.content_sha256 != listing.content_sha256 or listing_digest != listing.content_sha256:
        raise HTTPException(status_code=409, detail="Approved listing content checksum is stale or invalid")
    compliance_approval = db.scalar(select(ComplianceApproval).where(ComplianceApproval.report_id == compliance.id))
    current_compliance_fingerprint = _current_report_fingerprint(db, compliance)
    if not compliance_approval or compliance_approval.evidence_fingerprint != current_compliance_fingerprint:
        raise HTTPException(status_code=409, detail="Compliance report is missing a fresh approval for its current evidence and answers")
    if compliance.build_artifact_sha256 != artifact.sha256:
        raise HTTPException(status_code=409, detail="Approved compliance report is not bound to this AAB checksum")
    profile = db.get(SigningProfile, build.signing_profile_id) if build.signing_profile_id else None
    validation = artifact.validation or {}
    if not profile or profile.application_id != app.id or profile.test_only or not profile.production_approved_at:
        raise HTTPException(status_code=409, detail="A production-approved, non-test signing profile is required")
    expected_cert = (profile.expected_upload_certificate_sha256 or "").replace(":", "").lower()
    actual_cert = str(validation.get("certificate_sha256") or "").replace(":", "").lower()
    if not expected_cert or expected_cert != actual_cert or validation.get("signature_status") != "signed":
        raise HTTPException(status_code=409, detail="Signed AAB certificate does not match the expected upload certificate")
    if validation.get("structural_validation") != "passed" or validation.get("bundletool_validation") != "passed" or validation.get("sha256") != artifact.sha256:
        raise HTTPException(status_code=409, detail="Independent AAB integrity and bundle validation must pass")
    package = app.package_name or ""
    if not package or validation.get("application_id") != package:
        raise HTTPException(status_code=409, detail="Verified AAB package does not match the application package")
    if mode == "live":
        connection = _connection(db, app.id)
        if (connection.mode != "live" or connection.package_name != package
                or connection.status != "verified" or not connection.connection_approved_at):
            raise HTTPException(status_code=409, detail="Live Publishing API connection must be verified for the same package")
        if payload.track.casefold() != "internal":
            raise HTTPException(status_code=403, detail="Phase 7 live validation is limited to the explicitly discovered internal testing track")
    for locale, note in payload.release_notes.items():
        if not re.fullmatch(r"[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*", locale) or len(note) > 500:
            raise HTTPException(status_code=422, detail="Release notes require valid locales and at most 500 characters per locale")
    selected_assets: list[AssetVersion] = []
    for asset_id in payload.creative_asset_ids:
        asset = db.get(AssetVersion, asset_id)
        if not asset or asset.application_id != app.id:
            raise HTTPException(status_code=404, detail="Selected creative asset does not belong to this application")
        approval = db.scalar(select(AssetApproval).where(AssetApproval.asset_version_id == asset.id))
        if not approval or approval.sha256 != asset.sha256 or asset.approved_sha256 != asset.sha256:
            raise HTTPException(status_code=409, detail="Selected creative asset needs current checksum-bound approval")
        findings = list(db.scalars(select(AssetValidationFinding).where(AssetValidationFinding.asset_version_id == asset.id)))
        if any(item.severity == "error" for item in findings):
            raise HTTPException(status_code=409, detail="Selected creative asset has unresolved technical validation errors")
        if asset.kind == "actual-gameplay-capture" and asset.provenance.get("source_commit_sha") != analysis.commit_sha:
            raise HTTPException(status_code=409, detail="Gameplay screenshot is not verified against the selected release commit")
        if mode == "live" and asset.kind == "actual-gameplay-capture" and not asset.provenance.get("apk_sha256"):
            raise HTTPException(status_code=409, detail="Unverified gameplay captures cannot enter a live release")
        configured = Path(settings.creative_asset_dir).resolve()
        path = (configured / asset.relative_path).resolve()
        if not path.is_relative_to(configured) or not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != asset.sha256:
            raise HTTPException(status_code=409, detail="Creative asset is missing or failed SHA-256 integrity verification")
        selected_assets.append(asset)
    artifact_root = Path(settings.build_artifact_dir).expanduser()
    if not build or not verified_path(artifact_root, artifact.relative_path, artifact.sha256).is_file():
        raise HTTPException(status_code=409, detail="AAB could not be verified in immutable artifact storage")
    try:
        version_code = int(validation.get("version_code"))
    except (TypeError, ValueError):
        raise HTTPException(status_code=409, detail="AAB version code is unknown and cannot be included in a release") from None
    version_name_value = validation.get("version_name")
    if not isinstance(version_name_value, str) or not version_name_value.strip():
        raise HTTPException(status_code=409, detail="AAB version name is unknown and cannot be included in a release")
    version_name = version_name_value.strip()
    analysis_version_code = _listed_field(analysis.summary, "version_code")
    analysis_version_name = _listed_field(analysis.summary, "version_name")
    if analysis_version_code is None or analysis_version_name is None:
        raise HTTPException(status_code=409, detail="Static analysis has unresolved version metadata required for release verification")
    if analysis_version_code not in (str(version_code), version_code):
        raise HTTPException(status_code=409, detail="AAB version code differs from static analysis evidence")
    if analysis_version_name != version_name:
        raise HTTPException(status_code=409, detail="AAB version name differs from static analysis evidence")
    manifest = {"application_id": app.id, "package_name": package, "commit_sha": analysis.commit_sha,
        "analysis_report_id": analysis.id, "artifact_id": artifact.id, "artifact_sha256": artifact.sha256,
        "version_code": version_code, "version_name": version_name, "expected_upload_certificate_sha256": expected_cert,
        "artifact_validation": {key: validation.get(key) for key in ("structural_validation", "bundletool_validation", "signature_status", "publishing_eligibility", "native_library_compatibility")},
        "listing_version_id": listing.id, "listing_content_sha256": listing.content_sha256,
        "approved_creative_assets": [{"id": item.id, "sha256": item.sha256, "kind": item.kind} for item in selected_assets],
        "compliance_report_id": compliance.id, "compliance_fingerprint": current_compliance_fingerprint,
        "track": payload.track, "release_notes": payload.release_notes,
        "intended_status": payload.intended_status, "rollout_fraction": payload.rollout_fraction}
    return manifest, selected_assets


def _connection_json(row: GooglePlayConnection) -> dict:
    return {"id": row.id, "application_id": row.application_id, "mode": row.mode,
        "package_name": row.package_name, "credential_reference": row.credential_reference,
        "credential_configured": bool(settings.google_play_credentials_file), "status": row.status,
        "connection_approved": bool(row.connection_approved_at), "last_checked_at": row.last_checked_at.isoformat() if row.last_checked_at else None,
        "last_error_code": row.last_error_code, "credential_expires_at": row.credential_expires_at.isoformat() if row.credential_expires_at else None}


def _job_json(job: PublishingJob) -> dict:
    return {"id": job.id, "application_id": job.application_id, "manifest_id": job.manifest_id,
        "mode": job.mode, "operation": job.operation, "state": job.state, "progress": job.progress,
        "cancel_requested": job.cancel_requested, "error_code": job.error_code,
        "created_at": job.created_at.isoformat(), "updated_at": job.updated_at.isoformat()}


@router.put("/applications/{application_id}/google-play/connection")
def configure_connection(application_id: str, payload: ConnectionRequest, db: Session = Depends(get_db), user: str = Depends(current_user)) -> dict:
    app = _application(db, application_id)
    expected_package = app.package_name
    if not expected_package:
        latest = db.scalar(select(AnalysisReport).where(AnalysisReport.application_id == application_id).order_by(AnalysisReport.created_at.desc()))
        expected_package = _listed_field(latest.summary, "application_id") if latest else None
    if expected_package != payload.package_name:
        raise HTTPException(status_code=409, detail="Package name must match current Android analysis evidence")
    if payload.mode == "live" and settings.google_play_mode != "live":
        raise HTTPException(status_code=409, detail="Requested mode is not enabled by backend configuration")
    if payload.mode == "live" and not payload.credential_reference:
        raise HTTPException(status_code=422, detail="Live mode requires a protected credential reference")
    if payload.mode == "live" and payload.credential_reference == "service_account_file_env" and not settings.google_play_credentials_file:
        raise HTTPException(status_code=409, detail="Google Play service-account file reference is not configured in backend environment")
    row = db.scalar(select(GooglePlayConnection).where(GooglePlayConnection.application_id == app.id))
    if row and row.active_edit_job_id:
        raise HTTPException(status_code=409, detail="An existing Play edit must be committed, abandoned, or reconciled before changing connection configuration")
    if row is None:
        row = GooglePlayConnection(application_id=app.id, mode=payload.mode, package_name=payload.package_name,
            credential_reference=payload.credential_reference, status="configured_not_verified")
        db.add(row)
    else:
        row.mode, row.package_name, row.credential_reference = payload.mode, payload.package_name, payload.credential_reference
        row.status, row.last_error_code, row.last_checked_at = "configured_not_verified", None, None
        row.connection_approved_at = row.connection_approved_by = None
    db.add(SanitizedAuditLog(application_id=app.id, actor=user, action="configure_connection", state=row.status,
        details={"package_name": payload.package_name, "mode": payload.mode, "credential_reference": payload.credential_reference}))
    db.commit(); db.refresh(row)
    return _connection_json(row)


@router.get("/applications/{application_id}/google-play/connection")
def get_connection(application_id: str, db: Session = Depends(get_db), _: str = Depends(current_user)) -> dict:
    _application(db, application_id)
    row = db.scalar(select(GooglePlayConnection).where(GooglePlayConnection.application_id == application_id))
    return _connection_json(row) if row else {"application_id": application_id, "status": "not_configured", "mode": settings.google_play_mode}


@router.post("/applications/{application_id}/google-play/connection/approve")
def approve_connection(application_id: str, payload: dict, db: Session = Depends(get_db), user: str = Depends(current_user)) -> dict:
    row = _connection(db, application_id)
    if payload != {"package_name": row.package_name, "authorize_connection_test": True}:
        raise HTTPException(status_code=422, detail="Confirm the exact package and authorize a temporary Publishing API edit health check")
    row.connection_approved_at, row.connection_approved_by = datetime.now(UTC), user
    row.status = "connection_test_approved"
    db.add(SanitizedAuditLog(application_id=application_id, actor=user, action="connection_test_approval",
        state="approved", details={"package_name": row.package_name, "mode": row.mode}))
    db.commit()
    return _connection_json(row)


@router.post("/applications/{application_id}/google-play/connection/test")
def test_connection(application_id: str, db: Session = Depends(get_db), _: str = Depends(current_user)) -> dict:
    row = _connection(db, application_id)
    if row.mode == "dry_run":
        return {"status": "prepared_locally", "external_request_made": False, "package_name": row.package_name,
                "permission_diagnostic": "not tested; dry-run mode does not contact Google Play"}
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
        return {"status": "simulated", "external_request_made": False, "package_name": row.package_name,
                "tracks": tracks, "listings": listings, "bundles": bundles, "simulated": True}
    if not row.connection_approved_at:
        raise HTTPException(status_code=409, detail="Connection test requires an explicit package-bound approval; it creates and deletes a temporary edit")
    publisher = make_publisher("live", row.package_name)
    edit = None
    try:
        edit = publisher.create_edit()
        track_rows, listing_rows, bundle_rows = publisher.tracks(edit["id"]), publisher.listings(edit["id"]), publisher.bundles(edit["id"])
        # Read current store metadata through the supported edit-scoped API.
        try:
            details = publisher._execute("app details retrieval", publisher._api().edits().details().get(packageName=row.package_name, editId=edit["id"])) if isinstance(publisher, GooglePlayApiClient) else {}
        except GooglePlayError:
            details = {"status": "unsupported_or_unavailable"}
        publisher.delete_edit(edit["id"])
        row.status, row.last_error_code, row.last_checked_at = "verified", None, datetime.now(UTC)
        db.add(SanitizedAuditLog(application_id=application_id, actor=row.connection_approved_by or "unknown",
            action="connection_health_check", state="verified", details={"package_name": row.package_name,
                "tracks_count": len(track_rows), "listing_locales": [item.get("language") for item in listing_rows],
                "bundle_versions": [item.get("versionCode") for item in bundle_rows]}))
        # Snapshot track IDs discovered from this account, not a hard-coded list.
        for item in track_rows:
            track_id = item.get("track")
            if track_id:
                # Connection probe edits are recorded as a closed health-check session.
                db.add(SanitizedAuditLog(application_id=application_id, actor=row.connection_approved_by or "unknown",
                    action="track_discovery", state="observed", details={"track_id": track_id, "package_name": row.package_name}))
        db.commit()
        return {"status": "verified", "external_request_made": True, "package_name": row.package_name,
            "tracks": _safe_external(track_rows), "listings": _safe_external(listing_rows),
            "existing_bundles": _safe_external(bundle_rows), "application_details": _safe_external(details),
            "capability_note": "Publishing API requires an edit to read existing listings, tracks and bundle metadata; the temporary edit was deleted."}
    except GooglePlayError as exc:
        row.status, row.last_error_code, row.last_checked_at = "authentication_error" if exc.code == "authentication" else "permission_error", exc.code, datetime.now(UTC)
        db.commit()
        raise HTTPException(status_code=502, detail=f"Google Play connection test failed ({exc.code}).") from None
    finally:
        if edit:
            try:
                publisher.delete_edit(edit["id"])
            except GooglePlayError:
                row.status, row.last_error_code = "cleanup_required", "edit_cleanup_failed"
                db.commit()


@router.post("/applications/{application_id}/google-play/manifests", status_code=201)
def create_manifest(application_id: str, payload: ManifestRequest, db: Session = Depends(get_db), _: str = Depends(current_user)) -> dict:
    app = _application(db, application_id)
    connection = db.scalar(select(GooglePlayConnection).where(GooglePlayConnection.application_id == app.id))
    mode = connection.mode if connection else settings.google_play_mode
    data, _ = _manifest_ready(db, app, payload, mode)
    data["rollout_fraction"] = payload.rollout_fraction
    digest = _canonical(data)
    row = ReleaseManifest(application_id=app.id, artifact_id=payload.artifact_id,
        analysis_report_id=payload.analysis_report_id, listing_version_id=payload.listing_version_id,
        compliance_report_id=payload.compliance_report_id, commit_sha=data["commit_sha"], package_name=data["package_name"],
        version_code=data["version_code"], version_name=data["version_name"], artifact_sha256=data["artifact_sha256"],
        certificate_sha256=data["expected_upload_certificate_sha256"], creative_asset_ids=payload.creative_asset_ids,
        track=payload.track, release_notes=payload.release_notes, intended_status=payload.intended_status,
        manifest=data, fingerprint=digest)
    db.add(row)
    try:
        db.commit(); db.refresh(row)
    except IntegrityError:
        db.rollback()
        row = db.scalar(select(ReleaseManifest).where(ReleaseManifest.application_id == app.id, ReleaseManifest.fingerprint == digest))
    return {"id": row.id, "application_id": row.application_id, "package_name": row.package_name,
        "commit_sha": row.commit_sha, "manifest": row.manifest, "fingerprint": row.fingerprint,
        "approved": bool(row.approved_at), "state": "prepared_locally"}


@router.get("/applications/{application_id}/google-play/manifests")
def manifest_history(application_id: str, db: Session = Depends(get_db), _: str = Depends(current_user)) -> list[dict]:
    _application(db, application_id)
    return [{"id": row.id, "package_name": row.package_name, "commit_sha": row.commit_sha,
        "version_code": row.version_code, "version_name": row.version_name, "track": row.track,
        "creative_asset_ids": row.creative_asset_ids, "fingerprint": row.fingerprint,
        "approved": bool(row.approved_at), "created_at": row.created_at.isoformat()}
        for row in db.scalars(select(ReleaseManifest).where(ReleaseManifest.application_id == application_id).order_by(ReleaseManifest.created_at.desc()).limit(50))]


@router.get("/applications/{application_id}/google-play/manifests/{manifest_id}")
def get_manifest(application_id: str, manifest_id: str, db: Session = Depends(get_db), _: str = Depends(current_user)) -> dict:
    row = _manifest(db, application_id, manifest_id)
    return {"id": row.id, "manifest": row.manifest, "fingerprint": row.fingerprint,
        "approved": bool(row.approved_at), "approved_by": row.approved_by,
        "approval_fingerprints": {action: _approval_fingerprint(row, action) for action in sorted(APPROVAL_ACTIONS)},
        "state": "approved_internally" if row.approved_at else "prepared_locally"}


@router.post("/applications/{application_id}/google-play/manifests/{manifest_id}/approve")
def approve_manifest_action(application_id: str, manifest_id: str, payload: ApprovalRequest, db: Session = Depends(get_db), user: str = Depends(current_user)) -> dict:
    row = _manifest(db, application_id, manifest_id)
    if payload.action not in APPROVAL_ACTIONS or not payload.acknowledge_action:
        raise HTTPException(status_code=422, detail="Choose a supported action and explicitly acknowledge it")
    expected = _approval_fingerprint(row, payload.action)
    if payload.fingerprint != expected:
        raise HTTPException(status_code=409, detail="Approval fingerprint does not match the current exact release and action")
    if row.track.casefold() == "production" and payload.action in {"track_update", "commit_edit", "send_for_review", "production_rollout"} and not settings.google_play_allow_production:
        raise HTTPException(status_code=403, detail="Production rollout is disabled by backend configuration")
    if payload.action == "production_rollout":
        raise HTTPException(status_code=403, detail="Production rollout is disabled throughout Phase 7")
    approval = PublishingApproval(application_id=application_id, manifest_id=row.id, action=payload.action,
        fingerprint=expected, approved_by=user)
    db.add(approval)
    db.add(SanitizedAuditLog(application_id=application_id, actor=user, action=f"approve:{payload.action}",
        state="approved_internally", fingerprint=expected, details={"package_name": row.package_name, "track": row.track}))
    try:
        if payload.action == "create_edit":
            row.approved_at, row.approved_by = datetime.now(UTC), user
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="This exact action and fingerprint already have an approval") from exc
    return {"approval_id": approval.id, "action": payload.action, "fingerprint": expected,
        "approved_by": user, "approved_at": datetime.now(UTC).isoformat(), "external_action_performed": False}


@router.post("/applications/{application_id}/google-play/manifests/{manifest_id}/jobs", status_code=201)
def create_publishing_job(application_id: str, manifest_id: str, payload: JobRequest,
                          idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
                          db: Session = Depends(get_db), _: str = Depends(current_user)) -> dict:
    manifest = _manifest(db, application_id, manifest_id)
    key = (idempotency_key or "").strip()
    if len(key) < 8:
        raise HTTPException(status_code=422, detail="Publishing jobs require an Idempotency-Key of at least 8 characters")
    if payload.mode == "live":
        if settings.google_play_mode != "live":
            raise HTTPException(status_code=409, detail="Live Publishing API mode is disabled by backend configuration")
        _require_approval(db, manifest, "create_edit")
    prior = db.scalar(select(PublishingJob).where(PublishingJob.application_id == application_id, PublishingJob.idempotency_key == key))
    if prior:
        if prior.manifest_id != manifest.id or prior.mode != payload.mode:
            raise HTTPException(status_code=409, detail="Idempotency key already identifies a different publishing request")
        return _job_json(prior)
    row = PublishingJob(application_id=application_id, manifest_id=manifest.id, mode=payload.mode,
        idempotency_key=key, operation="prepare", operation_payload={}, state="prepared",
        progress="Release manifest is prepared locally", deadline_at=datetime.now(UTC) + timedelta(minutes=30))
    db.add(row); db.commit(); db.refresh(row)
    return _job_json(row)


@router.get("/applications/{application_id}/google-play/jobs")
def publishing_history(application_id: str, db: Session = Depends(get_db), _: str = Depends(current_user)) -> list[dict]:
    _application(db, application_id)
    return [_job_json(row) for row in db.scalars(select(PublishingJob).where(PublishingJob.application_id == application_id).order_by(PublishingJob.created_at.desc()).limit(100))]


@router.get("/applications/{application_id}/google-play/jobs/{job_id}")
def get_publishing_job(application_id: str, job_id: str, db: Session = Depends(get_db), _: str = Depends(current_user)) -> dict:
    return _job_json(_job(db, application_id, job_id))


@router.post("/applications/{application_id}/google-play/jobs/{job_id}/cancel")
def cancel_publishing_job(application_id: str, job_id: str, db: Session = Depends(get_db), _: str = Depends(current_user)) -> dict:
    job = _job(db, application_id, job_id)
    if job.state not in {"queued", "running"}:
        raise HTTPException(status_code=409, detail="Publishing operation is no longer cancellable")
    job.cancel_requested = True
    db.commit()
    return _job_json(job)


@router.post("/applications/{application_id}/google-play/jobs/{job_id}/operations", status_code=202)
def enqueue_operation(application_id: str, job_id: str, payload: OperationRequest,
                      idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
                      db: Session = Depends(get_db), _: str = Depends(current_user)) -> dict:
    parent = _job(db, application_id, job_id)
    if payload.operation not in LIVE_MUTATIONS | {"validate_edit", "reconcile"}:
        raise HTTPException(status_code=422, detail="Unsupported Publishing API operation")
    if contains_secret_material(json.dumps(payload.payload, ensure_ascii=False)):
        raise HTTPException(status_code=422, detail="Operation payload contains credential-like material")
    if parent.mode == "live":
        if payload.operation == "production_rollout":
            raise HTTPException(status_code=403, detail="Production rollout remains disabled in Phase 7")
        _require_approval(db, _manifest(db, application_id, parent.manifest_id),
                          APPROVAL_FOR_OPERATION.get(payload.operation, payload.operation))
        requested_track = payload.payload.get("track")
        if payload.operation == "update_track" and isinstance(requested_track, str) and requested_track.casefold() == "production":
            raise HTTPException(status_code=403, detail="Live track updates are limited to the explicitly discovered internal testing track")
    raw_key = (idempotency_key or "").strip()
    if len(raw_key) < 8:
        raise HTTPException(status_code=422, detail="Operation requires an Idempotency-Key of at least 8 characters")
    request_fp = _canonical({"parent": parent.id, "operation": payload.operation, "payload": payload.payload})
    attempt = db.scalar(select(ExternalOperationAttempt).where(
        ExternalOperationAttempt.application_id == application_id, ExternalOperationAttempt.idempotency_key == raw_key))
    if attempt:
        if attempt.request_fingerprint != request_fp:
            raise HTTPException(status_code=409, detail="Operation idempotency key was reused with a different request")
        existing = db.get(PublishingJob, attempt.job_id)
        return _job_json(existing)
    operation_job = PublishingJob(application_id=application_id, manifest_id=parent.manifest_id,
        mode=parent.mode, idempotency_key=raw_key, operation=payload.operation,
        operation_payload=payload.payload, state="queued", progress="Queued for the publishing worker",
        deadline_at=datetime.now(UTC) + timedelta(seconds=settings.google_play_request_timeout_seconds * 3))
    db.add(operation_job); db.flush()
    if payload.operation == "create_edit" and parent.mode == "live":
        connection = _connection(db, application_id)
        changed = db.execute(update(GooglePlayConnection).where(
            GooglePlayConnection.id == connection.id,
            GooglePlayConnection.active_edit_job_id.is_(None),
        ).values(active_edit_job_id=operation_job.id)).rowcount
        if changed != 1:
            db.rollback()
            raise HTTPException(status_code=409, detail="Another Play edit is already open or being created for this application")
    db.add(ExternalOperationAttempt(application_id=application_id, job_id=operation_job.id,
        operation=payload.operation, idempotency_key=raw_key, request_fingerprint=request_fp, state="queued"))
    db.add(SanitizedAuditLog(application_id=application_id, actor="authenticated-user",
        action=payload.operation, state="queued", fingerprint=_manifest(db, application_id, parent.manifest_id).fingerprint,
        details={"mode": parent.mode, "package_name": _manifest(db, application_id, parent.manifest_id).package_name}))
    try:
        db.commit(); db.refresh(operation_job)
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="Concurrent duplicate publishing operation") from exc
    return _job_json(operation_job)


@router.get("/applications/{application_id}/google-play/jobs/{job_id}/edit")
def get_edit(application_id: str, job_id: str, db: Session = Depends(get_db), _: str = Depends(current_user)) -> dict:
    job = _job(db, application_id, job_id)
    edit = db.scalar(select(PlayEditSession).where(PlayEditSession.job_id == job.id))
    return {"edit": {"id": edit.id, "external_edit_id": edit.edit_id, "state": edit.state,
            "expires_at": edit.expires_at.isoformat() if edit.expires_at else None} if edit else None,
        "job": _job_json(job)}


@router.get("/applications/{application_id}/google-play/jobs/{job_id}/tracks")
def list_track_snapshots(application_id: str, job_id: str, db: Session = Depends(get_db), _: str = Depends(current_user)) -> list[dict]:
    job = _job(db, application_id, job_id)
    edit = db.scalar(select(PlayEditSession).where(PlayEditSession.job_id == job.id))
    if not edit:
        raise HTTPException(status_code=409, detail="Create an approved edit before discovering tracks")
    return [{"track_id": row.track_id, "payload": row.payload, "observed_at": row.observed_at.isoformat()}
        for row in db.scalars(select(TrackSnapshot).where(TrackSnapshot.edit_session_id == edit.id).order_by(TrackSnapshot.observed_at.desc()))]


@router.post("/applications/{application_id}/google-play/jobs/{job_id}/listing-preview")
def preview_listing_sync(application_id: str, job_id: str, locale: str = "en-US", db: Session = Depends(get_db), _: str = Depends(current_user)) -> dict:
    job = _job(db, application_id, job_id)
    manifest = _manifest(db, application_id, job.manifest_id)
    edit = db.scalar(select(PlayEditSession).where(PlayEditSession.job_id == job.id))
    if not edit:
        raise HTTPException(status_code=409, detail="Create an edit before retrieving existing Play listing data")
    local = db.get(StoreListingVersion, manifest.listing_version_id)
    if not local:
        raise HTTPException(status_code=404, detail="Approved listing version is unavailable")
    if job.mode == "dry_run":
        before = {"mode": "dry_run", "message": "Existing listing was not queried"}
    elif job.mode == "mock":
        before = make_publisher("mock", manifest.package_name).get_listing(edit.edit_id, locale)
    else:
        before = make_publisher("live", manifest.package_name).get_listing(edit.edit_id, locale)
    proposed = local.content if locale == local.locale else (local.content.get("localization_draft", {}).get(locale) or {})
    after = {"title": proposed.get("title"), "shortDescription": proposed.get("short_description"),
             "fullDescription": proposed.get("full_description"), "releaseNotes": manifest.release_notes.get(locale, "")}
    if not after["title"] or not after["shortDescription"] or not after["fullDescription"]:
        raise HTTPException(status_code=409, detail="Selected approved listing version does not contain complete content for this locale")
    diff = {key: {"before": before.get(key), "after": value} for key, value in after.items() if before.get(key) != value}
    record = ListingSyncRecord(edit_session_id=edit.id, listing_version_id=local.id, locale=locale,
        before_snapshot=_safe_external(before), after_snapshot=after, state="preview")
    db.add(record); db.commit()
    return {"id": record.id, "locale": locale, "diff": diff, "mutation_performed": False,
        "before": _safe_external(before), "after": after, "mode": job.mode}


@router.get("/applications/{application_id}/google-play/jobs/{job_id}/history")
def external_operation_history(application_id: str, job_id: str, db: Session = Depends(get_db), _: str = Depends(current_user)) -> list[dict]:
    _job(db, application_id, job_id)
    return [{"operation": item.operation, "state": item.state, "error_code": item.error_code,
        "response": _safe_external(item.response_summary), "created_at": item.created_at.isoformat()}
        for item in db.scalars(select(ExternalOperationAttempt).where(
            ExternalOperationAttempt.application_id == application_id,
            ExternalOperationAttempt.job_id == job_id).order_by(ExternalOperationAttempt.created_at))]


@router.get("/applications/{application_id}/google-play/audit")
def publishing_audit(application_id: str, db: Session = Depends(get_db), _: str = Depends(current_user)) -> dict:
    _application(db, application_id)
    entries = list(db.scalars(select(SanitizedAuditLog).where(SanitizedAuditLog.application_id == application_id).order_by(SanitizedAuditLog.created_at.desc()).limit(200)))
    return {"application_id": application_id, "entries": [{"actor": row.actor, "action": row.action,
        "state": row.state, "fingerprint": row.fingerprint, "details": _safe_external(row.details),
        "created_at": row.created_at.isoformat()} for row in entries]}


def execute_publishing_operation(db: Session, job: PublishingJob, manifest: ReleaseManifest):
    """Worker-only adapter for one durable, approval-checked request."""
    operation, payload = job.operation, job.operation_payload or {}
    if job.cancel_requested:
        job.state, job.progress = "cancelled", "Cancelled before external operation"
        return
    connection = db.scalar(select(GooglePlayConnection).where(GooglePlayConnection.application_id == job.application_id))
    if job.mode == "live" and (not connection or connection.mode != "live" or connection.status != "verified" or not connection.connection_approved_at):
        raise GooglePlayError("connection_not_verified", "A verified, explicitly approved Google Play connection is required.")
    publisher = make_publisher(job.mode, manifest.package_name)
    edit = db.scalar(select(PlayEditSession).where(PlayEditSession.job_id == payload.get("parent_job_id"))) if payload.get("parent_job_id") else None
    if job.mode == "dry_run":
        job.state, job.progress = "completed", "Validated locally; no Google API request was made"
        return
    if not publisher:
        job.state, job.progress = "failed", "No Publishing API adapter is configured"
        job.error_code = "mode_unavailable"
        return
    if operation == "create_edit":
        if job.mode == "live" and (not connection or connection.active_edit_job_id != job.id):
            raise GooglePlayError("edit_lock_lost", "This application does not own the exclusive active edit slot.")
        data = publisher.create_edit()
        session = PlayEditSession(application_id=job.application_id, job_id=job.id,
            package_name=manifest.package_name, edit_id=str(data.get("id") or data.get("editId")), state="open",
            expires_at=_edit_expiry(data))
        db.add(session); db.flush()
        tracks = publisher.tracks(session.edit_id)
        for item in tracks:
            track_id = item.get("track")
            if track_id:
                db.add(TrackSnapshot(application_id=job.application_id, edit_session_id=session.id,
                    track_id=track_id, payload=_safe_external(item)))
        job.progress = "Google Play edit created; current account tracks discovered" if not publisher.simulated else "Simulated edit created; no Google API request was made"
    elif operation in {"validate_edit", "abandon_edit", "upload_aab", "sync_listing", "upload_image", "update_track", "commit_edit", "send_for_review", "reconcile"}:
        edit_id = payload.get("edit_session_id")
        edit = db.get(PlayEditSession, edit_id) if edit_id else None
        creator = db.get(PublishingJob, edit.job_id) if edit else None
        if (not edit or edit.application_id != job.application_id or not creator
                or creator.manifest_id != manifest.id or edit.package_name != manifest.package_name):
            raise GooglePlayError("edit_missing", "The selected publishing edit does not belong to this application.")
        if edit.expires_at and edit.expires_at <= datetime.now(UTC) and operation not in {"reconcile", "abandon_edit"}:
            edit.state = "expired"
            if connection and connection.active_edit_job_id == edit.job_id:
                connection.active_edit_job_id = None
            job.state, job.error_code = "failed", "edit_expired"
            job.progress = "The Google Play edit expired; prepare a fresh edit after reviewing external state"
            return
        if operation == "validate_edit":
            result = publisher.validate_edit(edit.edit_id)
            job.progress = "Edit validation completed; Google validation does not equal Play review or approval"
        elif operation == "abandon_edit":
            if edit.state != "open":
                raise GooglePlayError("edit_not_open", "Only an open Play edit can be abandoned.")
            result = publisher.delete_edit(edit.edit_id)
            edit.state = "abandoned"
            if connection and connection.active_edit_job_id == edit.job_id:
                connection.active_edit_job_id = None
            job.progress = "Edit abandoned"
        elif operation == "upload_aab":
            artifact = db.get(BuildArtifact, manifest.artifact_id)
            build = db.get(BuildJob, artifact.job_id) if artifact else None
            path = verified_path(Path(settings.build_artifact_dir), artifact.relative_path, artifact.sha256)
            if not build or not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != manifest.artifact_sha256:
                raise GooglePlayError("artifact_integrity", "Selected AAB failed an independent checksum check.")
            expected_version = manifest.version_code
            try:
                version_conflict = any(int(item.get("versionCode", -1)) == expected_version
                                       for item in publisher.bundles(edit.edit_id))
            except (TypeError, ValueError):
                version_conflict = False
            if version_conflict:
                raise GooglePlayError("version_conflict", "The selected version code already exists in this Google Play application.")
            result = publisher.upload_bundle(edit.edit_id, path)
            if not publisher.simulated and (int(result.get("versionCode", -1)) != expected_version or str(result.get("sha256", "")).casefold() != manifest.artifact_sha256.casefold()):
                raise GooglePlayError("upload_metadata_mismatch", "Google Play returned bundle metadata that did not match the approved manifest.", outcome_unknown=True)
            db.add(BundleUploadRecord(edit_session_id=edit.id, artifact_sha256=manifest.artifact_sha256,
                version_code=expected_version, state="simulated" if publisher.simulated else "uploaded",
                external_sha256=result.get("sha256"), external_sha1=result.get("sha1")))
            job.progress = "Simulated AAB upload; no file left this machine" if publisher.simulated else "AAB uploaded to the Google Play edit"
        elif operation == "sync_listing":
            preview_id = payload.get("preview_id")
            preview = db.get(ListingSyncRecord, preview_id) if preview_id else None
            if not preview or preview.edit_session_id != edit.id or preview.listing_version_id != manifest.listing_version_id:
                raise GooglePlayError("preview_missing", "A matching listing diff preview is required.")
            result = publisher.update_listing(edit.edit_id, preview.locale, {
                "title": preview.after_snapshot["title"], "shortDescription": preview.after_snapshot["shortDescription"],
                "fullDescription": preview.after_snapshot["fullDescription"]})
            preview.state = "simulated" if publisher.simulated else "applied"
            job.progress = "Simulated listing update" if publisher.simulated else "Listing fields updated in the Play edit"
        elif operation == "upload_image":
            asset = db.get(AssetVersion, payload.get("asset_id"))
            if (not asset or asset.id not in set(manifest.creative_asset_ids or [])
                    or asset.application_id != job.application_id or asset.approved_sha256 != asset.sha256):
                raise GooglePlayError("asset_not_approved", "Selected store asset does not have current application-scoped approval.")
            allowed_image_types = {
                "icon": {"icon"}, "feature-graphic": {"featureGraphic"},
                "phone-screenshot": {"phoneScreenshots"}, "marketing-screenshot": {"phoneScreenshots"},
                "tablet-screenshot": {"sevenInchScreenshots", "tenInchScreenshots"},
                "actual-gameplay-capture": {"phoneScreenshots", "sevenInchScreenshots", "tenInchScreenshots"},
            }
            if payload.get("image_type") not in IMAGE_TYPES or payload.get("image_type") not in allowed_image_types.get(asset.kind, set()):
                raise GooglePlayError("image_type", "Unsupported Google Play image type.")
            asset_path = (Path(settings.creative_asset_dir).resolve() / asset.relative_path).resolve()
            if not asset_path.is_relative_to(Path(settings.creative_asset_dir).resolve()) or not asset_path.is_file():
                raise GooglePlayError("asset_integrity", "Store asset is missing or outside immutable storage.")
            asset_data = asset_path.read_bytes()
            if hashlib.sha256(asset_data).hexdigest() != asset.sha256:
                raise GooglePlayError("asset_integrity", "Store asset failed SHA-256 verification.")
            if len(asset_data) > 12 * 1024 * 1024 or not verify_asset(asset_data, asset.kind)["valid"]:
                raise GooglePlayError("asset_validation", "Store image does not meet the checked type dimensions, format, transparency, and size rules.")
            result = publisher.upload_image(edit.edit_id, payload.get("locale", "en-US"), payload["image_type"], asset_path)
            db.add(ImageUploadRecord(edit_session_id=edit.id, asset_version_id=asset.id,
                locale=payload.get("locale", "en-US"), image_type=payload["image_type"],
                ordering_index=int(payload.get("ordering_index", 0)), state="simulated" if publisher.simulated else "uploaded"))
            job.progress = "Simulated image upload" if publisher.simulated else "Store image uploaded to edit"
        elif operation == "update_track":
            track_id = payload.get("track")
            discovered = db.scalar(select(TrackSnapshot.id).where(TrackSnapshot.edit_session_id == edit.id, TrackSnapshot.track_id == track_id))
            if not discovered or track_id != manifest.track:
                raise GooglePlayError("track_unknown", "Track identifier must be discovered from this app's Play Console edit.")
            if track_id.casefold() == "production":
                raise GooglePlayError("production_disabled", "Production track changes are disabled.")
            state = manifest.intended_status
            if state not in TRACK_PUBLICATION_STATUSES:
                raise GooglePlayError("release_state", "Unsupported release state.")
            release = {"name": f"PlayPublish {manifest.version_name}", "versionCodes": [manifest.version_code],
                "status": state, "releaseNotes": [{"language": locale, "text": note} for locale, note in manifest.release_notes.items()]}
            if manifest.manifest.get("rollout_fraction") is not None:
                release["userFraction"] = manifest.manifest["rollout_fraction"]
            result = publisher.update_track(edit.edit_id, track_id, release)
            job.progress = "Simulated track update" if publisher.simulated else "Release assigned to the discovered non-production track"
        elif operation in {"commit_edit", "send_for_review"}:
            if edit.state != "open":
                raise GooglePlayError("edit_not_open", "This Play edit is no longer open and cannot be committed twice.")
            if manifest.track.casefold() == "production":
                raise GooglePlayError("production_disabled", "Production commits are disabled in Phase 7.")
            uploaded = db.scalar(select(BundleUploadRecord.id).where(
                BundleUploadRecord.edit_session_id == edit.id,
                BundleUploadRecord.artifact_sha256 == manifest.artifact_sha256,
                BundleUploadRecord.state.in_({"uploaded", "simulated"})))
            if not uploaded:
                raise GooglePlayError("bundle_not_uploaded", "Commit is blocked until this manifest's AAB is uploaded or simulated in the selected edit.")
            result = publisher.commit_edit(edit.edit_id, changes_not_sent_for_review=operation == "commit_edit")
            edit.state = "simulated_committed" if publisher.simulated else "committed"
            if connection and connection.active_edit_job_id == edit.job_id:
                connection.active_edit_job_id = None
            job.progress = "Simulated commit; no changes were sent" if publisher.simulated else "Edit committed to the specified Play track; this is not a Google review approval"
        else:
            result = publisher.get_edit(edit.edit_id)
            edit.expires_at = _edit_expiry(result)
            job.progress = "External edit state reconciled"
        if not publisher.simulated:
            edit.last_reconciled_at = datetime.now(UTC)
    else:
        raise GooglePlayError("unsupported_operation", "Unsupported publishing operation.")
    attempts = list(db.scalars(select(ExternalOperationAttempt).where(ExternalOperationAttempt.job_id == job.id)))
    for attempt in attempts:
        attempt.state = "simulated" if publisher.simulated else "completed"
        attempt.response_summary = _safe_external(result if operation != "create_edit" else {"id": result.get("id"), "simulated": publisher.simulated})
    job.state = "completed"
    job.updated_at = datetime.now(UTC)
