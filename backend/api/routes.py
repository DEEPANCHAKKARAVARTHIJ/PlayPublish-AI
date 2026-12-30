import hashlib
import json
import os
import re
import secrets
import subprocess
import tempfile
import zipfile
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, UploadFile, status
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import ValidationError
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from backend.ai_usage import (
    idempotent_job,
    record_usage,
    recover_expired_reservations,
    reserve_monthly_budget,
    settle_monthly_budget,
)
from backend.analyzer.android import ANALYZER_VERSION
from backend.api.auth import current_user
from backend.api.schemas import (
    AnalysisStart,
    ApplicationCreate,
    ApplicationRead,
    ApprovalDecision,
    BuildStart,
    ExpectedCertificate,
    GameProfileUpdate,
    ListingApprovalRequest,
    ListingEdit,
    ListingGenerate,
    SigningProfileApproval,
    SigningProfileCreate,
    WorkflowRead,
    WorkflowStart,
)
from backend.builds.artifacts import _storage_lock, belongs_to_build, sha256_file, verified_path
from backend.builds.environment import detect_environment
from backend.builds.signing import (
    generate_keystore,
    inspect_keystore,
    reject_symlink_components,
    secure_signing_path,
)
from backend.creative_assets import (
    TEMPLATES,
    checksum,
    create_asset,
    encode_png,
    load_image,
    verify_asset,
)
from backend.database.db import get_db
from backend.database.models import (
    AIGenerationJob,
    AIUsageMonth,
    AnalysisJob,
    AnalysisReport,
    Application,
    Approval,
    AssetApproval,
    AssetGenerationJob,
    AssetValidationFinding,
    AssetVersion,
    BuildArtifact,
    BuildJob,
    CaptureDeviceLease,
    CaptureJob,
    ConfirmedApplicationFeature,
    EmulatorProfile,
    GameProfile,
    ListingValidationFinding,
    ReleaseManifest,
    RepositoryConnection,
    ScreenshotScenario,
    SigningProfile,
    StoreListingApproval,
    StoreListingDraft,
    StoreListingLocalization,
    StoreListingVersion,
    WorkflowRun,
)
from backend.integrations.github import GitHubError, configured_client, token_is_configured
from backend.listings import (
    KNOWN_FACTS,
    PROMPT_VERSION,
    TYPED_FEATURE_VALUES,
    ListingContent,
    confirmed_facts,
    estimate_generation_cost,
    generate_openai,
    mock_listing,
    month_key,
    sanitize_listing,
    validate_listing,
)
from backend.orchestrator.mock_workflow import decide_approval, start_mock_workflow
from backend.package_identity import application_package
from backend.security.secrets import redact_secrets
from backend.security.signing_secrets import SecretScope
from backend.security.signing_secrets import diagnostics as signing_diagnostics
from backend.settings import settings

router = APIRouter()


def real_evidence_filter(application: Application):
    """Simulated fixture reports never become default evidence for real applications."""
    from sqlalchemy import or_, true

    if application.simulated:
        return true()
    marker = AnalysisReport.summary["simulated"]
    return or_(marker.as_boolean().is_(None), marker.as_boolean().is_(False))


def _real_application(db: Session, application_id: str) -> Application:
    app = _application(db, application_id)
    if app.simulated:
        raise HTTPException(
            status_code=409,
            detail="Simulated applications are isolated from real repository, build and publishing services",
        )
    return app


def _application(db: Session, application_id: str) -> Application:
    app = db.get(Application, application_id)
    if app is None:
        raise HTTPException(status_code=404, detail="Application not found")
    return app


def _github_error(exc: GitHubError) -> HTTPException:
    code = 404 if exc.status_code in (401, 403, 404) else exc.status_code
    return HTTPException(status_code=code, detail=str(exc))


@router.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "mode": "local"}


def _asset_path(record: AssetVersion) -> Path:
    configured = Path(settings.creative_asset_dir)
    reject_symlink_components(configured)
    root = configured.resolve()
    unresolved = root / record.relative_path
    reject_symlink_components(unresolved)
    candidate = unresolved.resolve()
    if not candidate.is_relative_to(root):
        raise HTTPException(status_code=410, detail="Asset path is invalid")
    return candidate


def _asset_json(record: AssetVersion, db: Session | None = None) -> dict:
    path = _asset_path(record)
    valid = path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == record.sha256
    findings = []
    if db:
        findings = [{"code": row.code, "severity": row.severity, "details": row.details}
                    for row in db.scalars(select(AssetValidationFinding).where(
                        AssetValidationFinding.asset_version_id == record.id))]
    # UI does not imply game capture for generated designs.
    return {"id": record.id, "kind": record.kind, "sha256": record.sha256,
            "size_bytes": record.size_bytes, "provenance": record.provenance,
            "approved": record.approved_sha256 == record.sha256, "integrity_valid": valid,
            "download_url": f"/applications/{record.application_id}/assets/{record.id}/download",
            "findings": findings}


def _target_app_foreground(activity_dump: str, package_name: str) -> bool:
    foreground = [line for line in activity_dump.splitlines()
                  if "topResumedActivity" in line or "mResumedActivity" in line]
    return bool(foreground and any(package_name in line for line in foreground))


@router.get("/applications/{application_id}/assets/templates")
def creative_templates(application_id: str, db: Session = Depends(get_db), _: str = Depends(current_user)) -> dict:
    _application(db, application_id)
    return {"templates": [{"id": name, "name": name.replace("-", " ").title()} for name in TEMPLATES],
            "device_readiness": detect_adb_devices()}


@router.get("/applications/{application_id}/screenshot-scenarios")
def list_screenshot_scenarios(application_id: str, db: Session = Depends(get_db), _: str = Depends(current_user)) -> list[dict]:
    _application(db, application_id)
    return [{"id": item.id, "name": item.name, "actions": item.actions}
            for item in db.scalars(select(ScreenshotScenario).where(ScreenshotScenario.application_id == application_id))]


@router.post("/applications/{application_id}/screenshot-scenarios", status_code=status.HTTP_201_CREATED)
def save_screenshot_scenario(application_id: str, payload: dict,
                             db: Session = Depends(get_db), _: str = Depends(current_user)) -> dict:
    _application(db, application_id)
    name, actions = payload.get("name"), payload.get("actions")
    if not isinstance(name, str) or not name.strip() or len(name) > 120:
        raise HTTPException(status_code=422, detail="Scenario name must contain 1 to 120 characters")
    if not isinstance(actions, list) or not 1 <= len(actions) <= 30:
        raise HTTPException(status_code=422, detail="Scenarios require between 1 and 30 structured actions")
    wait_total = 0
    allowed = {"launch", "wait", "tap", "swipe", "back", "verify_screen", "capture"}
    clean = []
    for action in actions:
        if not isinstance(action, dict) or action.get("type") not in allowed:
            raise HTTPException(status_code=422, detail="Scenario actions must use the supported structured action types")
        kind = action["type"]
        if kind == "wait":
            seconds = action.get("seconds")
            if not isinstance(seconds, int) or not 0 <= seconds <= 30:
                raise HTTPException(status_code=422, detail="Wait duration must be 0â€“30 seconds")
            wait_total += seconds
            clean.append({"type": kind, "seconds": seconds})
        elif kind == "tap":
            x, y = action.get("x"), action.get("y")
            if not all(isinstance(v, int) and 0 <= v <= 1000 for v in (x, y)):
                raise HTTPException(status_code=422, detail="Tap coordinates must be normalized integers from 0 to 1000")
            clean.append({"type": kind, "x": x, "y": y})
        elif kind == "swipe":
            coords = [action.get(key) for key in ("x1", "y1", "x2", "y2")]
            duration = action.get("duration_ms", 300)
            if not all(isinstance(v, int) and 0 <= v <= 1000 for v in coords) or not isinstance(duration, int) or not 50 <= duration <= 2000:
                raise HTTPException(status_code=422, detail="Swipe coordinates and duration are outside safe bounds")
            clean.append({"type": kind, "x1": coords[0], "y1": coords[1], "x2": coords[2], "y2": coords[3], "duration_ms": duration})
        elif kind == "verify_screen":
            text = action.get("text")
            if not isinstance(text, str) or not text.strip() or len(text) > 200:
                raise HTTPException(status_code=422, detail="Screen verification requires 1â€“200 characters")
            clean.append({"type": kind, "text": text})
        else:
            clean.append({"type": kind})
    if wait_total > 120:
        raise HTTPException(status_code=422, detail="Total scenario wait time cannot exceed 120 seconds")
    scenario = ScreenshotScenario(application_id=application_id, name=name.strip(), actions=clean)
    db.add(scenario); db.commit(); db.refresh(scenario)
    return {"id": scenario.id, "name": scenario.name, "actions": scenario.actions}


# Process-local secret proving a capture call came from the in-process worker; never exposed.
CAPTURE_WORKER_TOKEN = secrets.token_hex(32)


def detect_adb_devices() -> dict:
    from backend.builds.environment import sdk_tool

    adb = sdk_tool("adb", "platform-tools")
    if not adb:
        return {"available": False, "adb_path": None, "devices": [], "message": "Android SDK Platform Tools / ADB not detected"}
    try:
        result = subprocess.run([adb, "devices", "-l"], capture_output=True, text=True, timeout=8, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return {"available": True, "adb_path": adb, "devices": [], "message": "ADB probe failed or timed out"}
    devices = []
    for line in result.stdout.splitlines()[1:]:
        fields = line.split()
        if len(fields) >= 2 and fields[1] == "device":
            devices.append({"serial": fields[0], "profile": "emulator" if fields[0].startswith("emulator-") else "physical", "disposable": fields[0].startswith("emulator-")})
    devices.sort(key=lambda item: (not item["disposable"], item["serial"]))
    return {"available": result.returncode == 0, "adb_path": adb, "devices": devices,
            "message": "Select a device explicitly; emulator profiles are preferred"}


@router.get("/applications/{application_id}/assets")
def list_creative_assets(application_id: str, db: Session = Depends(get_db), _: str = Depends(current_user)) -> list[dict]:
    _application(db, application_id)
    return [_asset_json(item, db) for item in db.scalars(select(AssetVersion).where(
        AssetVersion.application_id == application_id).order_by(AssetVersion.created_at.desc()))]


@router.post("/applications/{application_id}/assets/source", status_code=status.HTTP_201_CREATED)
async def upload_creative_source(application_id: str, file: UploadFile,
                                 db: Session = Depends(get_db), _: str = Depends(current_user)) -> dict:
    _application(db, application_id)
    data = await file.read(12 * 1024 * 1024 + 1)
    try:
        source = load_image(data)
    except Exception as exc:
        raise HTTPException(status_code=422, detail="Source must be a bounded, valid PNG, JPEG or WebP image") from exc
    # Original user content is stored independently and is never mislabeled as a live capture.
    output = encode_png(source)
    return _persist_asset(db, application_id, "user-source", output,
                          {"origin": "user-upload", "original_filename": Path(file.filename or "image").name[:160]})


def _persist_asset(db: Session, application_id: str, kind: str, data: bytes, provenance: dict,
                   preserve_provenance: bool = False) -> dict:
    digest = checksum(data)
    duplicate = db.scalar(select(AssetVersion).where(AssetVersion.application_id == application_id,
        AssetVersion.sha256 == digest).limit(1))
    if duplicate and not preserve_provenance:
        db.add(AssetValidationFinding(asset_version_id=duplicate.id, code="duplicate-content",
            severity="warning", details="Another generation request produced identical SHA-256 content."))
        db.commit()
        return _asset_json(duplicate, db)
    configured = Path(settings.creative_asset_dir)
    reject_symlink_components(configured)
    base = configured.resolve()
    base.mkdir(parents=True, exist_ok=True)
    suffix = f"-{uuid4().hex}" if duplicate or preserve_provenance else ""
    name = f"{application_id}/{digest}{suffix}.png"
    target = (base / name).resolve()
    if not target.is_relative_to(base):
        raise HTTPException(status_code=422, detail="Unsafe asset path")
    target.parent.mkdir(parents=True, exist_ok=True)
    # Quota check and publication happen under the cross-process storage lock, so
    # concurrent writers cannot both pass the check and exceed the quota together.
    with _storage_lock(base):
        _write_asset_locked(base, target, data)
    if sha256_file(target) != digest:
        raise HTTPException(status_code=409, detail="Immutable asset collision failed integrity verification")
    job = AssetGenerationJob(application_id=application_id, status="completed")
    db.add(job)
    db.flush()
    record = AssetVersion(application_id=application_id, job_id=job.id, kind=kind,
                          relative_path=name, sha256=digest, size_bytes=len(data), provenance=provenance)
    db.add(record)
    db.flush()
    db.commit()
    db.refresh(record)
    return _asset_json(record, db)


def _write_asset_locked(base: Path, target: Path, data: bytes) -> None:
    if not target.exists():
        used = sum(item.stat().st_size for item in base.rglob("*") if item.is_file() and not item.is_symlink())
        if used + len(data) > settings.max_creative_asset_storage_mb * 1024 * 1024:
            raise HTTPException(status_code=413, detail="Creative asset storage quota is exhausted")
        temporary_path = None
        try:
            with tempfile.NamedTemporaryFile(mode="wb", dir=target.parent, prefix=".asset-", suffix=".tmp", delete=False) as stream:
                temporary_path = Path(stream.name)
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            # Hard-link publication is atomic and exclusive: a competing writer cannot
            # expose a partially written target or replace an existing immutable asset.
            os.link(temporary_path, target)
        except FileExistsError:
            pass
        except OSError as exc:
            raise HTTPException(status_code=500, detail="Could not atomically store the creative asset") from exc
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)


@router.post("/applications/{application_id}/assets/generate", status_code=status.HTTP_201_CREATED)
def generate_creative_asset(application_id: str, payload: dict,
                            db: Session = Depends(get_db), _: str = Depends(current_user)) -> dict:
    app = _application(db, application_id)
    kind, template = payload.get("kind"), payload.get("template", "clean-gameplay-showcase")
    if kind not in {"icon", "feature-graphic", "phone-screenshot", "tablet-screenshot", "marketing-screenshot"}:
        raise HTTPException(status_code=422, detail="Unsupported creative asset kind")
    title = str(payload.get("title") or app.name)[:80]
    caption = str(payload.get("caption") or "")[:100]
    locale = payload.get("locale", "en-US")
    if locale not in {"en-US", "en-GB", "hi-IN", "ta-IN", "es-ES", "fr-FR"}:
        raise HTTPException(status_code=422, detail="Choose a supported locale for promotional copy")
    font_scale = payload.get("font_scale", 1.0)
    if isinstance(font_scale, bool) or not isinstance(font_scale, (int, float)) or not 0.5 <= font_scale <= 2.0:
        raise HTTPException(status_code=422, detail="Font scale must be between 0.5 and 2.0")
    for color_key in ("background", "accent"):
        if payload.get(color_key) is not None and not isinstance(payload[color_key], str):
            raise HTTPException(status_code=422, detail="Colors must use #RRGGBB format")
    binding = payload.get("release_binding")
    if binding is not None and (
        not isinstance(binding, dict)
        or set(binding) != {"run_id", "commit_sha"}
        or not isinstance(binding.get("run_id"), str)
        or not re.fullmatch(r"[0-9a-f-]{36}", binding["run_id"])
        or not isinstance(binding.get("commit_sha"), str)
        or not re.fullmatch(r"[0-9a-f]{40}", binding["commit_sha"])
    ):
        raise HTTPException(status_code=422, detail="Release binding needs a workflow run id and exact commit")
    source = None
    source_id = payload.get("source_asset_id")
    if source_id:
        source_record = db.scalar(select(AssetVersion).where(AssetVersion.id == source_id,
            AssetVersion.application_id == application_id,
            AssetVersion.kind.in_(["user-source", "actual-gameplay-capture"])))
        if source_record is None:
            raise HTTPException(status_code=404, detail="Verified source artwork or gameplay capture not found")
        source_path = _asset_path(source_record)
        if not source_path.is_file() or hashlib.sha256(source_path.read_bytes()).hexdigest() != source_record.sha256:
            raise HTTPException(status_code=409, detail="Source image integrity check failed")
        source = load_image(source_path.read_bytes())
    try:
        output = encode_png(create_asset(kind, template, title, caption, payload.get("background"),
            payload.get("accent"), source, payload.get("device_frame") is True, float(font_scale),
            settings.creative_font_path))
        validation = verify_asset(output, kind)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if binding:
        digest = checksum(output)
        for existing in db.scalars(select(AssetVersion).where(
                AssetVersion.application_id == application_id, AssetVersion.sha256 == digest)):
            if (existing.provenance or {}).get("release_binding") == binding:
                return {**_asset_json(existing, db), "validation": validation}
    record_json = _persist_asset(db, application_id, kind, output,
        {"origin": "deterministic-local-render", "template": template, "source_asset_id": source_id,
         "source_provenance": (source_record.provenance if source_id else None),
         "caption_locale": locale, "font_scale": font_scale,
         "licensed_font_configured": bool(settings.creative_font_path), "capture_type": "marketing-design-only",
         **({"release_binding": binding} if binding else {})}, preserve_provenance=bool(binding))
    record = db.get(AssetVersion, record_json["id"])
    for finding in validation["findings"]:
        db.add(AssetValidationFinding(asset_version_id=record.id, **finding))
    db.commit()
    record_json["validation"] = validation
    return record_json


@router.post("/applications/{application_id}/assets/{asset_id}/approve")
def approve_creative_asset(application_id: str, asset_id: str,
                           db: Session = Depends(get_db), approved_by: str = Depends(current_user)) -> dict:
    asset = db.scalar(select(AssetVersion).where(AssetVersion.id == asset_id,
        AssetVersion.application_id == application_id))
    if asset is None:
        raise HTTPException(status_code=404, detail="Asset not found")
    path = _asset_path(asset)
    if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != asset.sha256:
        raise HTTPException(status_code=409, detail="Asset changed or failed checksum verification")
    findings = list(db.scalars(select(AssetValidationFinding).where(AssetValidationFinding.asset_version_id == asset.id)))
    if any(item.severity == "error" for item in findings):
        raise HTTPException(status_code=409, detail="Resolve technical validation errors before approval")
    now = datetime.now(UTC)
    changed = db.execute(update(AssetVersion).where(AssetVersion.id == asset.id,
        AssetVersion.sha256 == asset.sha256, AssetVersion.approved_sha256.is_(None))
        .values(approved_sha256=asset.sha256).execution_options(synchronize_session=False)).rowcount
    if changed != 1:
        db.rollback()
        raise HTTPException(status_code=409, detail="Asset approval changed concurrently")
    db.add(AssetApproval(asset_version_id=asset.id, approved_by=approved_by, sha256=asset.sha256, created_at=now))
    db.commit()
    asset.approved_sha256 = asset.sha256
    return _asset_json(asset, db)


@router.get("/applications/{application_id}/assets/{asset_id}/download")
def download_creative_asset(application_id: str, asset_id: str,
                            db: Session = Depends(get_db), _: str = Depends(current_user)) -> FileResponse:
    asset = db.scalar(select(AssetVersion).where(AssetVersion.id == asset_id,
        AssetVersion.application_id == application_id))
    if asset is None:
        raise HTTPException(status_code=404, detail="Asset not found")
    path = _asset_path(asset)
    if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != asset.sha256:
        raise HTTPException(status_code=409, detail="Asset checksum verification failed")
    return FileResponse(path, media_type="image/png", filename=f"{asset.kind}-{asset.sha256[:12]}.png")


@router.post("/applications/{application_id}/screenshot-captures", status_code=status.HTTP_201_CREATED)
def run_screenshot_capture(application_id: str, payload: dict,
                           db: Session = Depends(get_db), _: str = Depends(current_user)) -> dict:
    app = _application(db, application_id)
    scenario = db.scalar(select(ScreenshotScenario).where(
        ScreenshotScenario.id == payload.get("scenario_id"), ScreenshotScenario.application_id == application_id))
    artifact = db.scalar(select(BuildArtifact).where(BuildArtifact.id == payload.get("artifact_id")))
    if scenario is None or artifact is None:
        raise HTTPException(status_code=404, detail="Scenario or build artifact not found")
    build = db.get(BuildJob, artifact.job_id)
    if build is None or build.application_id != application_id or artifact.artifact_type != "apk":
        raise HTTPException(status_code=422, detail="Capture requires an APK belonging to this application")
    expected_package = artifact.validation.get("application_id")
    if (not isinstance(expected_package, str)
            or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+", expected_package)
            or application_package(db, app) not in (None, expected_package)):
        raise HTTPException(status_code=409, detail="APK package identity is unknown or does not match the application")
    serial = payload.get("device_serial")
    readiness = detect_adb_devices()
    device = next((item for item in readiness["devices"] if item["serial"] == serial), None)
    if not device:
        raise HTTPException(status_code=409, detail="Select an online ADB device explicitly")
    if device["profile"] == "physical" and payload.get("confirm_physical_device") is not True:
        raise HTTPException(status_code=409, detail="Physical device capture requires explicit confirmation; disposable emulators are preferred")
    adb = readiness["adb_path"]
    if not adb:
        raise HTTPException(status_code=503, detail="ADB is unavailable")
    emulator = db.scalar(select(EmulatorProfile).where(EmulatorProfile.adb_serial == serial))
    if emulator is None:
        emulator = EmulatorProfile(name=f"{device['profile']} {serial}", adb_serial=serial, disposable=device["disposable"])
        db.add(emulator)
        db.flush()
    device_profile = {"id": emulator.id, "serial": serial, "profile": device["profile"], "disposable": device["disposable"],
                      "physical_device_confirmed": payload.get("confirm_physical_device") is True}
    internal_job_id = payload.get("_capture_job_id")
    if any(str(key).startswith("_") for key in payload) and payload.get("_internal_token") != CAPTURE_WORKER_TOKEN:
        # Worker-only fields are honoured only from the in-process capture worker.
        raise HTTPException(status_code=422, detail="Unsupported capture fields")
    if internal_job_id:
        capture = db.scalar(select(CaptureJob).where(CaptureJob.id == internal_job_id,
            CaptureJob.application_id == application_id, CaptureJob.status == "running",
            CaptureJob.worker_id == payload.get("_capture_worker_id")))
        if capture is None or capture.device_serial != serial:
            raise HTTPException(status_code=404, detail="Running capture job not found for this worker")
    else:
        now = datetime.now(UTC)
        db.execute(delete(CaptureDeviceLease).where(CaptureDeviceLease.lease_expires_at < now))
        capture = CaptureJob(application_id=application_id, artifact_sha256=artifact.sha256,
            source_commit_sha=build.commit_sha, device_profile=device_profile,
            scenario_id=scenario.id, status="queued", device_serial=serial,
            deadline_at=now + timedelta(seconds=180), lease_expires_at=now + timedelta(seconds=240))
        db.add(capture); db.flush()
        db.add(CaptureDeviceLease(device_serial=serial, capture_job_id=capture.id,
            lease_expires_at=now + timedelta(seconds=240)))
        try:
            db.commit(); db.refresh(capture)
        except IntegrityError as exc:
            db.rollback()
            raise HTTPException(status_code=409, detail="This Android device is already reserved for another screenshot capture") from exc
        return {"id": capture.id, "status": "queued", "artifact_sha256": artifact.sha256,
                "source_commit_sha": build.commit_sha, "device_profile": device_profile,
                "scenario_id": scenario.id, "screenshots": []}
    captured_assets = []
    deadline = datetime.now(UTC) + timedelta(seconds=180)

    def adb_run(*args: str, timeout: int = 10, binary: bool = False):
        if datetime.now(UTC) > deadline:
            raise TimeoutError("Screenshot scenario exceeded its execution deadline")
        result = subprocess.run([adb, "-s", serial, *args], capture_output=True, timeout=timeout, check=False)
        if result.returncode != 0:
            raise RuntimeError("ADB action failed")
        return result.stdout if binary else result.stdout.decode("utf-8", errors="replace")

    def check_cancelled() -> None:
        with db.get_bind().connect() as connection:
            cancelled = connection.execute(select(CaptureJob.cancel_requested).where(CaptureJob.id == capture.id)).scalar_one_or_none()
        if cancelled:
            raise InterruptedError("Capture cancellation requested")

    try:
        if not belongs_to_build(artifact.relative_path, application_id, build.id, artifact.sha256):
            raise RuntimeError("APK storage identity does not match its build record")
        apk_path = verified_path(Path(settings.build_artifact_dir), artifact.relative_path, artifact.sha256)
        if apk_path.stat().st_size > settings.max_build_artifact_mb * 1024 * 1024:
            raise RuntimeError("APK exceeds the configured installation limit")
        adb_run("install", "-r", str(apk_path), timeout=60)
        installed_path = adb_run("shell", "pm", "path", expected_package).strip()
        if not installed_path.startswith("package:"):
            raise RuntimeError("Installed package identity could not be verified")
        adb_run("shell", "monkey", "-p", expected_package, "1", timeout=15)
        for action in scenario.actions:
            check_cancelled()
            kind = action["type"]
            if kind == "launch":
                adb_run("shell", "monkey", "-p", expected_package, "1", timeout=15)
            elif kind == "wait":
                import time

                # Waits stay cancellable and never outlive the capture deadline.
                finish = time.monotonic() + float(action["seconds"])
                while time.monotonic() < finish:
                    check_cancelled()
                    time.sleep(min(0.5, max(0.0, finish - time.monotonic())))
            elif kind == "tap":
                size = adb_run("shell", "wm", "size").strip().split(":")[-1].strip()
                width, height = (int(part) for part in size.split("x", 1))
                adb_run("shell", "input", "tap", str(width * action["x"] // 1000), str(height * action["y"] // 1000))
            elif kind == "swipe":
                size = adb_run("shell", "wm", "size").strip().split(":")[-1].strip()
                width, height = (int(part) for part in size.split("x", 1))
                coords = [width * action[key] // 1000 if key.startswith("x") else height * action[key] // 1000
                          for key in ("x1", "y1", "x2", "y2")]
                adb_run("shell", "input", "swipe", *(str(value) for value in coords), str(action["duration_ms"]))
            elif kind == "back":
                adb_run("shell", "input", "keyevent", "4")
            elif kind == "verify_screen":
                adb_run("shell", "uiautomator", "dump", "/sdcard/playpublish-window.xml", timeout=15)
                hierarchy = adb_run("shell", "cat", "/sdcard/playpublish-window.xml", timeout=8)
                if action["text"].casefold() not in hierarchy.casefold():
                    raise RuntimeError("Expected screen text was not found")
                adb_run("shell", "rm", "-f", "/sdcard/playpublish-window.xml", timeout=5)
            elif kind == "capture":
                activity_dump = adb_run("shell", "dumpsys", "activity", "activities", timeout=12)
                if not _target_app_foreground(activity_dump, expected_package):
                    raise RuntimeError("The target application is not verified in the foreground; capture was withheld")
                data = adb_run("exec-out", "screencap", "-p", timeout=15, binary=True)
                if not data or len(data) > 12 * 1024 * 1024:
                    raise RuntimeError("Screenshot was empty or exceeded 12 MiB")
                load_image(data)
                validation = verify_asset(data, "actual-gameplay-capture")
                asset = _persist_asset(db, application_id, "actual-gameplay-capture", data,
                    {"origin": "selected-adb-device", "apk_sha256": artifact.sha256, "capture_id": capture.id,
                     "source_commit_sha": build.commit_sha, "device_profile": capture.device_profile,
                     "scenario_id": scenario.id, "capture_type": "actual-device-screenshot"},
                    preserve_provenance=True)
                asset_record = db.get(AssetVersion, asset["id"])
                for finding in validation["findings"]:
                    db.add(AssetValidationFinding(asset_version_id=asset_record.id, **finding))
                db.commit()
                asset["validation"] = validation
                captured_assets.append(asset)
            if kind not in {"wait", "verify_screen"}:
                adb_run("shell", "pidof", expected_package, timeout=5)
        db.refresh(capture)
        owner = payload.get("_capture_worker_id")
        if capture.status != "running" or (owner and capture.worker_id != owner):
            # The lease was lost (for example recovered by another process): never
            # overwrite the state that process recorded.
            raise RuntimeError("Capture lease was lost before completion")
        capture.status = "completed"
        db.commit()
    except Exception as exc:
        capture.status = "cancelled" if isinstance(exc, InterruptedError) else "failed"
        capture.error_code = "capture_cancelled" if isinstance(exc, InterruptedError) else "capture_failed"
        capture.worker_id, capture.lease_expires_at = None, None
        db.commit()
        if isinstance(exc, InterruptedError):
            raise HTTPException(status_code=409, detail="Screenshot capture was cancelled") from exc
        message = str(exc) if isinstance(exc, (HTTPException, TimeoutError)) else "Capture failed; device output is not exposed."
        raise HTTPException(status_code=502, detail=message) from exc
    finally:
        db.execute(delete(CaptureDeviceLease).where(CaptureDeviceLease.capture_job_id == capture.id))
        capture.worker_id, capture.lease_expires_at = None, None
        db.commit()
    capture.error_code = None
    capture.worker_id, capture.lease_expires_at = None, None
    return {"id": capture.id, "status": capture.status, "artifact_sha256": capture.artifact_sha256,
            "source_commit_sha": capture.source_commit_sha, "device_profile": capture.device_profile,
            "scenario_id": scenario.id, "screenshots": captured_assets}


@router.get("/applications/{application_id}/screenshot-captures")
def list_capture_jobs(application_id: str, db: Session = Depends(get_db), _: str = Depends(current_user)) -> list[dict]:
    _application(db, application_id)
    return [{"id": job.id, "status": job.status, "artifact_sha256": job.artifact_sha256,
             "source_commit_sha": job.source_commit_sha, "device_profile": job.device_profile,
             "scenario_id": job.scenario_id, "cancel_requested": job.cancel_requested,
             "error_code": job.error_code, "created_at": job.created_at.isoformat()}
            for job in db.scalars(select(CaptureJob).where(CaptureJob.application_id == application_id)
                                  .order_by(CaptureJob.created_at.desc()).limit(50))]


@router.get("/applications/{application_id}/screenshot-captures/{capture_id}")
def screenshot_capture_status(application_id: str, capture_id: str,
                              db: Session = Depends(get_db), _: str = Depends(current_user)) -> dict:
    job = db.scalar(select(CaptureJob).where(CaptureJob.id == capture_id,
        CaptureJob.application_id == application_id))
    if job is None:
        raise HTTPException(status_code=404, detail="Screenshot capture not found")
    assets = [item for item in db.scalars(select(AssetVersion).where(
        AssetVersion.application_id == application_id, AssetVersion.kind == "actual-gameplay-capture"))
        if item.provenance.get("capture_id") == job.id]
    return {"id": job.id, "status": job.status, "error_code": job.error_code,
        "artifact_sha256": job.artifact_sha256, "source_commit_sha": job.source_commit_sha,
        "device_profile": job.device_profile, "scenario_id": job.scenario_id,
        "screenshots": [_asset_json(item, db) for item in assets]}


@router.post("/applications/{application_id}/screenshot-captures/{capture_id}/cancel")
def cancel_capture_job(application_id: str, capture_id: str,
                       db: Session = Depends(get_db), _: str = Depends(current_user)) -> dict:
    _application(db, application_id)
    changed = db.execute(update(CaptureJob).where(CaptureJob.id == capture_id,
        CaptureJob.application_id == application_id, CaptureJob.status == "running",
        CaptureJob.cancel_requested.is_(False)).values(cancel_requested=True)
        .execution_options(synchronize_session=False)).rowcount
    if changed != 1:
        raise HTTPException(status_code=409, detail="Capture is no longer running or was already cancelled")
    db.commit()
    return {"id": capture_id, "cancel_requested": True}


@router.get("/applications/{application_id}/assets/export")
def export_approved_assets(application_id: str, manifest_id: str = Query(min_length=1, max_length=36),
                           db: Session = Depends(get_db), _: str = Depends(current_user)) -> StreamingResponse:
    _application(db, application_id)
    release = db.scalar(select(ReleaseManifest).where(ReleaseManifest.id == manifest_id,
        ReleaseManifest.application_id == application_id))
    if release is None:
        raise HTTPException(status_code=404, detail="Release manifest not found for this application")
    selected_ids = set(release.creative_asset_ids or [])
    if not selected_ids:
        raise HTTPException(status_code=404, detail="This release manifest has no approved creative assets")
    assets = list(db.scalars(select(AssetVersion).where(
        AssetVersion.application_id == application_id,
        AssetVersion.id.in_(selected_ids),
        AssetVersion.approved_sha256 == AssetVersion.sha256).order_by(AssetVersion.created_at)))
    if len(assets) != len(selected_ids):
        raise HTTPException(status_code=409, detail="One or more release-bound assets are missing or no longer approved")
    if len(assets) > 40 or sum(item.size_bytes for item in assets) > 100 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Approved asset export exceeds bounded ZIP limits")
    # Spooled: small exports stay in memory, large ones spill to a temporary file, and the
    # response streams in bounded chunks instead of copying the whole archive.
    output = tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024)  # noqa: SIM115 - closed by the stream
    manifest = {"release_manifest_id": release.id, "release_fingerprint": release.fingerprint,
        "package_name": release.package_name, "commit_sha": release.commit_sha, "assets": []}
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        for asset in assets:
            path = _asset_path(asset)
            data = path.read_bytes()
            if hashlib.sha256(data).hexdigest() != asset.sha256:
                raise HTTPException(status_code=409, detail="An asset failed checksum verification")
            archive.writestr(f"{asset.kind}/{asset.sha256}.png", data)
            manifest["assets"].append({"id": asset.id, "kind": asset.kind, "sha256": asset.sha256, "provenance": asset.provenance})
        archive.writestr("manifest.json", json.dumps(manifest, sort_keys=True, indent=2))
    output.seek(0)

    def chunks():
        try:
            while block := output.read(1024 * 1024):
                yield block
        finally:
            output.close()

    return StreamingResponse(chunks(), media_type="application/zip",
        headers={"Content-Disposition": f"attachment; filename=playpublish-{application_id}-{release.id}-assets.zip"})


@router.post("/applications", response_model=ApplicationRead, status_code=status.HTTP_201_CREATED)
def create_application(
    payload: ApplicationCreate,
    db: Session = Depends(get_db),
    _: str = Depends(current_user),
) -> Application:
    app = Application(
        name=payload.name, repository_url=str(payload.repository_url), simulated=payload.simulated
    )
    db.add(app)
    db.commit()
    db.refresh(app)
    return app


@router.get("/applications", response_model=list[ApplicationRead])
def list_applications(
    db: Session = Depends(get_db), _: str = Depends(current_user)
) -> list[Application]:
    return list(db.scalars(select(Application).order_by(Application.created_at.desc())))


@router.get("/dashboard/metrics")
def dashboard_metrics(
    db: Session = Depends(get_db), _: str = Depends(current_user)
) -> dict[str, int]:
    return {
        "applications": db.scalar(select(func.count()).select_from(Application)) or 0,
        "analysis_queued": db.scalar(
            select(func.count()).select_from(AnalysisJob).where(AnalysisJob.status == "queued")
        )
        or 0,
        "analysis_running": db.scalar(
            select(func.count()).select_from(AnalysisJob).where(AnalysisJob.status == "running")
        )
        or 0,
        "analysis_completed": db.scalar(
            select(func.count()).select_from(AnalysisJob).where(AnalysisJob.status == "completed")
        )
        or 0,
        "analysis_failed": db.scalar(
            select(func.count()).select_from(AnalysisJob).where(AnalysisJob.status == "failed")
        )
        or 0,
        "build_queued": db.scalar(
            select(func.count()).select_from(BuildJob).where(BuildJob.status == "queued")
        )
        or 0,
        "build_running": db.scalar(
            select(func.count()).select_from(BuildJob).where(BuildJob.status == "running")
        )
        or 0,
        "build_completed": db.scalar(
            select(func.count()).select_from(BuildJob).where(BuildJob.status == "completed")
        )
        or 0,
        "build_failed": db.scalar(
            select(func.count()).select_from(BuildJob).where(BuildJob.status == "failed")
        )
        or 0,
    }


@router.post("/applications/{application_id}/repository/validate")
def validate_repository(
    application_id: str, db: Session = Depends(get_db), _: str = Depends(current_user)
) -> dict:
    app = _real_application(db, application_id)
    owner, repo = configured_client().from_url(app.repository_url)
    try:
        item = configured_client().repository(owner, repo)
    except GitHubError as exc:
        raise _github_error(exc) from exc
    if item.size_kb > settings.max_repository_size_mb * 1024:
        raise HTTPException(status_code=413, detail="Repository exceeds the configured size limit")
    connection = db.scalar(
        select(RepositoryConnection).where(RepositoryConnection.application_id == app.id)
    )
    values = {
        "owner": item.owner,
        "repository": item.name,
        "visibility": item.visibility,
        "default_branch": item.default_branch,
        "repository_size_kb": item.size_kb,
    }
    if connection is None:
        connection = RepositoryConnection(application_id=app.id, **values)
        db.add(connection)
    else:
        for key, value in values.items():
            setattr(connection, key, value)
    db.commit()
    return {
        "id": connection.id,
        **values,
        "repository_url": app.repository_url,
        "token_configured": token_is_configured(),
    }


@router.get("/applications/{application_id}/repository")
def repository_metadata(
    application_id: str, db: Session = Depends(get_db), _: str = Depends(current_user)
) -> dict:
    app = _application(db, application_id)
    connection = db.scalar(
        select(RepositoryConnection).where(RepositoryConnection.application_id == app.id)
    )
    if connection is None:
        raise HTTPException(status_code=404, detail="Repository has not been validated")
    return {
        "id": connection.id,
        "repository_url": app.repository_url,
        "owner": connection.owner,
        "repository": connection.repository,
        "visibility": connection.visibility,
        "default_branch": connection.default_branch,
        "repository_size_kb": connection.repository_size_kb,
        "token_configured": token_is_configured(),
    }


@router.get("/applications/{application_id}/repository/branches")
def repository_branches(
    application_id: str, db: Session = Depends(get_db), _: str = Depends(current_user)
) -> list[dict]:
    _application(db, application_id)
    connection = db.scalar(
        select(RepositoryConnection).where(RepositoryConnection.application_id == application_id)
    )
    if connection is None:
        raise HTTPException(status_code=409, detail="Validate the repository first")
    try:
        return configured_client().branches(connection.owner, connection.repository)
    except GitHubError as exc:
        raise _github_error(exc) from exc


@router.get("/applications/{application_id}/repository/commits")
def repository_commit(
    application_id: str, branch: str, db: Session = Depends(get_db), _: str = Depends(current_user)
) -> dict:
    _application(db, application_id)
    connection = db.scalar(
        select(RepositoryConnection).where(RepositoryConnection.application_id == application_id)
    )
    if connection is None:
        raise HTTPException(status_code=409, detail="Validate the repository first")
    try:
        commits = configured_client().commits(connection.owner, connection.repository, branch)
        return {"branch": branch, "commits": commits}
    except GitHubError as exc:
        raise _github_error(exc) from exc


@router.post("/applications/{application_id}/analysis", status_code=status.HTTP_202_ACCEPTED)
def start_analysis(
    application_id: str,
    payload: AnalysisStart,
    db: Session = Depends(get_db),
    _: str = Depends(current_user),
) -> dict:
    app = _real_application(db, application_id)
    connection = db.scalar(
        select(RepositoryConnection).where(RepositoryConnection.application_id == app.id)
    )
    if connection is None:
        raise HTTPException(status_code=409, detail="Validate the repository first")
    branch = payload.branch or connection.default_branch
    try:
        github = configured_client()
        if payload.commit_sha:
            commits = github.commits(connection.owner, connection.repository, branch)
            if not any(item["commit_sha"] == payload.commit_sha for item in commits):
                raise HTTPException(
                    status_code=422,
                    detail="Selected commit is not in the selected branch's recent history",
                )
        sha = github.commit(connection.owner, connection.repository, payload.commit_sha or branch)
    except GitHubError as exc:
        raise _github_error(exc) from exc
    prior = db.scalar(
        select(AnalysisReport)
        .where(
            AnalysisReport.application_id == app.id,
            AnalysisReport.commit_sha == sha,
            AnalysisReport.analyzer_version == ANALYZER_VERSION,
            real_evidence_filter(app),
        )
        .order_by(AnalysisReport.created_at.desc())
    )
    if prior and not payload.force_reanalysis:
        job = db.get(AnalysisJob, prior.job_id)
        if job:
            return _job_json(job, prior)
    active = db.scalar(
        select(AnalysisJob).where(
            AnalysisJob.application_id == app.id,
            AnalysisJob.commit_sha == sha,
            AnalysisJob.status.in_(["queued", "running"]),
        )
    )
    if active:
        return _job_json(active)
    attempts = (
        db.scalar(
            select(func.count())
            .select_from(AnalysisJob)
            .where(AnalysisJob.application_id == app.id, AnalysisJob.commit_sha == sha)
        )
        or 0
    )
    if attempts >= 3 and not payload.force_reanalysis:
        raise HTTPException(
            status_code=409, detail="Retry limit reached for this repository commit"
        )
    job = AnalysisJob(
        application_id=app.id,
        repository_connection_id=connection.id,
        branch=branch,
        commit_sha=sha,
        attempt_index=attempts + 1,
        status="queued",
        progress="Queued",
        analyzer_version=ANALYZER_VERSION,
        force_reanalysis=payload.force_reanalysis,
    )
    db.add(job)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = db.scalar(
            select(AnalysisJob).where(
                AnalysisJob.application_id == app.id,
                AnalysisJob.commit_sha == sha,
                AnalysisJob.status.in_(["queued", "running"]),
            )
        )
        if existing:
            return _job_json(existing)
        raise HTTPException(status_code=409, detail="Analysis job could not be queued")
    db.refresh(job)
    return _job_json(job)


@router.post(
    "/applications/{application_id}/analysis/{job_id}/retry", status_code=status.HTTP_202_ACCEPTED
)
def retry_analysis(
    application_id: str,
    job_id: str,
    db: Session = Depends(get_db),
    _: str = Depends(current_user),
) -> dict:
    app = _real_application(db, application_id)
    previous = db.scalar(
        select(AnalysisJob).where(AnalysisJob.id == job_id, AnalysisJob.application_id == app.id)
    )
    if previous is None:
        raise HTTPException(status_code=404, detail="Analysis job not found")
    if previous.status != "failed":
        raise HTTPException(status_code=409, detail="Only failed analysis jobs can be retried")
    attempts = (
        db.scalar(
            select(func.count())
            .select_from(AnalysisJob)
            .where(
                AnalysisJob.application_id == app.id, AnalysisJob.commit_sha == previous.commit_sha
            )
        )
        or 0
    )
    if attempts >= 3:
        raise HTTPException(
            status_code=409, detail="Retry limit reached for this repository commit"
        )
    connection = db.get(RepositoryConnection, previous.repository_connection_id)
    job = AnalysisJob(
        application_id=app.id,
        repository_connection_id=connection.id,
        branch=previous.branch,
        commit_sha=previous.commit_sha,
        attempt_index=attempts + 1,
        status="queued",
        progress="Retry queued",
        attempt_count=previous.attempt_count,
    )
    db.add(job)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = db.scalar(
            select(AnalysisJob).where(
                AnalysisJob.application_id == app.id,
                AnalysisJob.commit_sha == previous.commit_sha,
                AnalysisJob.status.in_(["queued", "running"]),
            )
        )
        if existing:
            return _job_json(existing)
        raise HTTPException(status_code=409, detail="Analysis retry could not be queued")
    db.refresh(job)
    return _job_json(job)


def _job_json(job: AnalysisJob, report: AnalysisReport | None = None) -> dict:
    return {
        "id": job.id,
        "application_id": job.application_id,
        "branch": job.branch,
        "commit_sha": job.commit_sha,
        "status": job.status,
        "progress": job.progress,
        "attempt_count": job.attempt_count,
        "analyzer_version": job.analyzer_version,
        "error": job.error,
        "report_id": report.id if report else None,
        "report": report.summary if report else None,
    }


@router.get("/build-environment")
def build_environment(_: str = Depends(current_user)) -> dict:
    return detect_environment()


def _secret_scope(app: Application) -> SecretScope:
    return SecretScope(app.id, app.package_name)


def _signing_ready(app: Application, store_ref: str, key_ref: str) -> bool:
    states = signing_diagnostics(store_ref, key_ref, _secret_scope(app))
    return states["store_password"] == states["key_password"] == "available"


def _require_signing_secrets(app: Application, store_ref: str, key_ref: str, code: int) -> None:
    """Both references must be administrator-bound to this application and present."""
    if _signing_ready(app, store_ref, key_ref):
        return
    states = signing_diagnostics(store_ref, key_ref, _secret_scope(app)).values()
    if "not_bound" in states or "invalid_reference" in states:
        detail = (
            "Signing secret references must be bound to this application by the administrator "
            "(SIGNING_SECRET_BINDINGS)"
        )
    else:
        detail = "Referenced signing secrets must be configured on the backend"
    raise HTTPException(status_code=code, detail=detail)


def _signing_profile_json(profile: SigningProfile) -> dict:
    return {
        "id": profile.id,
        "application_id": profile.application_id,
        "name": profile.name,
        "key_alias": profile.key_alias,
        "certificate_sha256": profile.certificate_sha256,
        "expected_upload_certificate_sha256": profile.expected_upload_certificate_sha256,
        "test_only": profile.test_only,
        "keystore_configured": bool(profile.keystore_path),
        "key_generation_approved": profile.key_generation_approved_at is not None,
        "key_generation_approved_at": profile.key_generation_approved_at,
        "key_generation_approved_by": profile.key_generation_approved_by,
        "production_approved": profile.production_approved_at is not None,
        "production_approved_at": profile.production_approved_at,
        "production_approved_by": profile.production_approved_by,
        "created_at": profile.created_at,
    }


@router.post("/applications/{application_id}/signing-profiles", status_code=status.HTTP_201_CREATED)
def create_signing_profile(
    application_id: str,
    payload: SigningProfileCreate,
    db: Session = Depends(get_db),
    _: str = Depends(current_user),
) -> dict:
    app = _application(db, application_id)
    _require_signing_secrets(app, payload.store_password_env, payload.key_password_env, 422)
    profile = SigningProfile(
        application_id=app.id,
        name=payload.name,
        key_alias=payload.key_alias,
        store_password_env=payload.store_password_env,
        key_password_env=payload.key_password_env,
        expected_upload_certificate_sha256=(payload.expected_upload_certificate_sha256 or "")
        .replace(":", "")
        .lower()
        or None,
        test_only=payload.test_only,
    )
    db.add(profile)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=409, detail="A signing profile with this name already exists"
        ) from exc
    db.refresh(profile)
    return _signing_profile_json(profile)


@router.post("/applications/{application_id}/signing-profiles/{profile_id}/import")
async def import_signing_keystore(
    application_id: str,
    profile_id: str,
    request: Request,
    db: Session = Depends(get_db),
    _: str = Depends(current_user),
) -> dict:
    profile = db.scalar(
        select(SigningProfile).where(
            SigningProfile.id == profile_id, SigningProfile.application_id == application_id
        )
    )
    if profile is None:
        raise HTTPException(status_code=404, detail="Signing profile not found")
    if profile.keystore_path:
        raise HTTPException(
            status_code=409, detail="This signing profile already has an immutable keystore"
        )
    if (
        request.headers.get("content-type", "").split(";", 1)[0].strip()
        != "application/octet-stream"
    ):
        raise HTTPException(
            status_code=415, detail="Upload the keystore as application/octet-stream"
        )
    if (
        request.headers.get("content-length", "").isdigit()
        and int(request.headers["content-length"]) > 20 * 1024 * 1024
    ):
        raise HTTPException(status_code=413, detail="Keystore must be between 1 byte and 20 MiB")
    contents = bytearray()
    async for chunk in request.stream():
        if len(contents) + len(chunk) > 20 * 1024 * 1024:
            raise HTTPException(
                status_code=413, detail="Keystore must be between 1 byte and 20 MiB"
            )
        contents.extend(chunk)
    if not contents:
        raise HTTPException(status_code=413, detail="Keystore must be between 1 byte and 20 MiB")
    root = Path(settings.signing_profile_dir).expanduser()
    try:
        reject_symlink_components(root)
    except RuntimeError as exc:
        raise HTTPException(
            status_code=409, detail="Signing profile directory cannot contain symlinks"
        ) from exc
    root.mkdir(parents=True, exist_ok=True)
    if root.is_symlink():
        raise HTTPException(status_code=409, detail="Signing profile directory cannot be a symlink")
    try:
        secure_signing_path(root, directory=True)
    except RuntimeError as exc:
        raise HTTPException(
            status_code=500, detail="Signing storage permissions could not be secured"
        ) from exc
    root = root.resolve()
    destination = root / f"{profile.id}.keystore"
    if destination.exists() or destination.is_symlink():
        raise HTTPException(status_code=409, detail="Keystore destination already exists")
    fd, temporary_name = tempfile.mkstemp(prefix=".keystore-", dir=root)
    temporary = Path(temporary_name)
    linked = False
    try:
        with os.fdopen(fd, "wb") as stream:
            secure_signing_path(temporary)
            stream.write(contents)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            fingerprint = inspect_keystore(
                temporary,
                profile.key_alias,
                profile.store_password_env,
                profile.key_password_env,
                _secret_scope(_application(db, profile.application_id)),
            )
        except RuntimeError as exc:
            raise HTTPException(
                status_code=422, detail="Keystore password or alias verification failed"
            ) from exc
        expected = profile.expected_upload_certificate_sha256
        if expected and expected != fingerprint:
            raise HTTPException(
                status_code=422,
                detail="Keystore certificate does not match the expected upload certificate",
            )
        os.link(temporary, destination)
        linked = True
        profile.keystore_path = str(destination)
        profile.certificate_sha256 = fingerprint
        db.commit()
    except Exception:
        if linked:
            destination.unlink(missing_ok=True)
        db.rollback()
        raise
    finally:
        temporary.unlink(missing_ok=True)
    db.refresh(profile)
    return _signing_profile_json(profile)


@router.post("/applications/{application_id}/signing-profiles/{profile_id}/approve-key-generation")
def approve_key_generation(
    application_id: str,
    profile_id: str,
    payload: SigningProfileApproval,
    db: Session = Depends(get_db),
    approver: str = Depends(current_user),
) -> dict:
    profile = db.scalar(
        select(SigningProfile).where(
            SigningProfile.id == profile_id, SigningProfile.application_id == application_id
        )
    )
    if profile is None:
        raise HTTPException(status_code=404, detail="Signing profile not found")
    if not payload.approved or profile.keystore_path or profile.key_generation_approved_at:
        raise HTTPException(
            status_code=409,
            detail="Key generation requires one explicit approval before a keystore exists",
        )
    profile.key_generation_approved_at = datetime.now(UTC)
    profile.key_generation_approved_by = approver
    db.commit()
    db.refresh(profile)
    return _signing_profile_json(profile)


@router.post("/applications/{application_id}/signing-profiles/{profile_id}/generate")
def generate_signing_keystore(
    application_id: str,
    profile_id: str,
    db: Session = Depends(get_db),
    _: str = Depends(current_user),
) -> dict:
    profile = db.scalar(
        select(SigningProfile).where(
            SigningProfile.id == profile_id, SigningProfile.application_id == application_id
        )
    )
    if profile is None:
        raise HTTPException(status_code=404, detail="Signing profile not found")
    if not profile.key_generation_approved_at or profile.keystore_path:
        raise HTTPException(
            status_code=409, detail="Explicit key-generation approval is required first"
        )
    root = Path(settings.signing_profile_dir).expanduser()
    try:
        reject_symlink_components(root)
    except RuntimeError as exc:
        raise HTTPException(
            status_code=409, detail="Signing profile directory cannot contain symlinks"
        ) from exc
    root.mkdir(parents=True, exist_ok=True)
    if root.is_symlink():
        raise HTTPException(status_code=409, detail="Signing profile directory cannot be a symlink")
    try:
        secure_signing_path(root, directory=True)
    except RuntimeError as exc:
        raise HTTPException(
            status_code=500, detail="Signing storage permissions could not be secured"
        ) from exc
    final_path = root.resolve() / f"{profile.id}.keystore"
    if final_path.exists() or final_path.is_symlink():
        raise HTTPException(status_code=409, detail="Keystore destination already exists")
    fd, temporary_name = tempfile.mkstemp(prefix=f".{profile.id}-", suffix=".keystore", dir=root)
    os.close(fd)
    path = Path(temporary_name)
    path.unlink(missing_ok=True)
    linked = False
    try:
        fingerprint = generate_keystore(
            path,
            profile.key_alias,
            profile.store_password_env,
            profile.key_password_env,
            _secret_scope(_application(db, profile.application_id)),
        )
        secure_signing_path(path)
        expected = profile.expected_upload_certificate_sha256
        if expected and expected != fingerprint:
            raise HTTPException(
                status_code=422,
                detail="Generated certificate does not match the expected upload certificate",
            )
        os.link(path, final_path)
        linked = True
    except RuntimeError as exc:
        raise HTTPException(
            status_code=422, detail="Keystore generation failed; check backend secrets and JDK"
        ) from exc
    except Exception:
        if linked:
            final_path.unlink(missing_ok=True)
        raise
    finally:
        path.unlink(missing_ok=True)
    secure_signing_path(final_path)
    profile.keystore_path = str(final_path)
    profile.certificate_sha256 = fingerprint
    try:
        db.commit()
    except Exception:
        final_path.unlink(missing_ok=True)
        db.rollback()
        raise
    db.refresh(profile)
    return _signing_profile_json(profile)


@router.post("/applications/{application_id}/signing-profiles/{profile_id}/approve-production")
def approve_production_signing(
    application_id: str,
    profile_id: str,
    payload: SigningProfileApproval,
    db: Session = Depends(get_db),
    approver: str = Depends(current_user),
) -> dict:
    profile = db.scalar(
        select(SigningProfile).where(
            SigningProfile.id == profile_id, SigningProfile.application_id == application_id
        )
    )
    if profile is None:
        raise HTTPException(status_code=404, detail="Signing profile not found")
    if (
        not payload.approved
        or profile.test_only
        or not profile.keystore_path
        or not profile.certificate_sha256
    ):
        raise HTTPException(
            status_code=409,
            detail="Production approval requires a verified non-test keystore and explicit approval",
        )
    if profile.expected_upload_certificate_sha256 != profile.certificate_sha256:
        raise HTTPException(
            status_code=409,
            detail="Verified certificate must match the expected upload certificate",
        )
    profile.production_approved_at = datetime.now(UTC)
    profile.production_approved_by = approver
    db.commit()
    db.refresh(profile)
    return _signing_profile_json(profile)


@router.put(
    "/applications/{application_id}/signing-profiles/{profile_id}/expected-upload-certificate"
)
def set_expected_upload_certificate(
    application_id: str,
    profile_id: str,
    payload: ExpectedCertificate,
    db: Session = Depends(get_db),
    _: str = Depends(current_user),
) -> dict:
    profile = db.scalar(
        select(SigningProfile).where(
            SigningProfile.id == profile_id, SigningProfile.application_id == application_id
        )
    )
    if profile is None:
        raise HTTPException(status_code=404, detail="Signing profile not found")
    if profile.test_only or not profile.keystore_path or profile.production_approved_at:
        raise HTTPException(
            status_code=409,
            detail="Expected certificate is only configurable for an unapproved production profile",
        )
    profile.expected_upload_certificate_sha256 = payload.certificate_sha256.replace(":", "").lower()
    db.commit()
    db.refresh(profile)
    return _signing_profile_json(profile)


@router.get("/applications/{application_id}/signing-profiles")
def list_signing_profiles(
    application_id: str,
    db: Session = Depends(get_db),
    _: str = Depends(current_user),
) -> list[dict]:
    _application(db, application_id)
    profiles = db.scalars(
        select(SigningProfile)
        .where(SigningProfile.application_id == application_id)
        .order_by(SigningProfile.created_at)
    )
    return [_signing_profile_json(profile) for profile in profiles]


@router.get("/applications/{application_id}/signing-profiles/{profile_id}/credential-status")
def signing_credential_status(
    application_id: str,
    profile_id: str,
    db: Session = Depends(get_db),
    _: str = Depends(current_user),
) -> dict:
    """Availability of the bound signing secrets; never their values or file locations."""
    app = _application(db, application_id)
    profile = db.scalar(
        select(SigningProfile).where(
            SigningProfile.id == profile_id, SigningProfile.application_id == app.id
        )
    )
    if profile is None:
        raise HTTPException(status_code=404, detail="Signing profile not found")
    states = signing_diagnostics(
        profile.store_password_env, profile.key_password_env, _secret_scope(app)
    )
    return {
        **states,
        "keystore_present": bool(profile.keystore_path)
        and Path(profile.keystore_path).is_file()
        and not Path(profile.keystore_path).is_symlink(),
        "ready": states["store_password"] == states["key_password"] == "available",
    }


@router.post("/applications/{application_id}/builds", status_code=status.HTTP_202_ACCEPTED)
def start_build(
    application_id: str,
    payload: BuildStart,
    db: Session = Depends(get_db),
    _: str = Depends(current_user),
) -> dict:
    app = _real_application(db, application_id)
    connection = db.scalar(
        select(RepositoryConnection).where(RepositoryConnection.application_id == app.id)
    )
    if connection is None:
        raise HTTPException(status_code=409, detail="Validate the repository first")
    if connection.repository_size_kb > settings.max_build_repository_mb * 1024:
        raise HTTPException(status_code=413, detail="Repository exceeds the configured build limit")
    normalized_variant = payload.variant[0].upper() + payload.variant[1:]
    is_release = normalized_variant.endswith("Release")
    if payload.artifact_type == "aab" and not is_release:
        raise HTTPException(status_code=422, detail="Android App Bundles require a Release variant")
    if payload.sign_release and not is_release:
        raise HTTPException(
            status_code=422, detail="Only a Release variant can use the release signer"
        )
    signing_profile = None
    if payload.sign_release:
        if not payload.signing_profile_id:
            raise HTTPException(
                status_code=409, detail="Select an application-specific signing profile"
            )
        signing_profile = db.scalar(
            select(SigningProfile).where(
                SigningProfile.id == payload.signing_profile_id,
                SigningProfile.application_id == app.id,
            )
        )
        if (
            signing_profile is None
            or not signing_profile.keystore_path
            or not signing_profile.certificate_sha256
            or Path(signing_profile.keystore_path).is_symlink()
            or not Path(signing_profile.keystore_path).is_file()
            or not _signing_ready(
                app, signing_profile.store_password_env, signing_profile.key_password_env
            )
        ):
            raise HTTPException(
                status_code=409,
                detail="Signing profile is incomplete or its secret references are unavailable",
            )
        if not signing_profile.test_only and (
            not signing_profile.production_approved_at
            or signing_profile.expected_upload_certificate_sha256
            != signing_profile.certificate_sha256
        ):
            raise HTTPException(
                status_code=409,
                detail="Production signing requires explicit profile approval and a matching upload certificate",
            )
    elif payload.signing_profile_id:
        raise HTTPException(status_code=422, detail="A signing profile requires sign_release=true")
    branch = payload.branch or connection.default_branch
    try:
        github = configured_client()
        if payload.commit_sha:
            commits = github.commits(connection.owner, connection.repository, branch)
            if not any(item["commit_sha"] == payload.commit_sha for item in commits):
                raise HTTPException(
                    status_code=422,
                    detail="Selected commit is not in the selected branch's recent history",
                )
        sha = github.commit(connection.owner, connection.repository, payload.commit_sha or branch)
    except GitHubError as exc:
        raise _github_error(exc) from exc
    latest_report = db.scalar(
        select(AnalysisReport)
        .where(
            AnalysisReport.application_id == app.id,
            AnalysisReport.commit_sha == sha,
            AnalysisReport.analyzer_version == ANALYZER_VERSION,
            real_evidence_filter(app),
        )
        .order_by(AnalysisReport.created_at.desc())
    )
    if latest_report is None:
        raise HTTPException(
            status_code=409,
            detail="Analyze this exact commit before selecting an Android application module to build",
        )
    module = next(
        (
            item
            for item in latest_report.summary.get("modules", [])
            if item.get("path") == payload.module_path
        ),
        None,
    )
    if module is None or module.get("kind") != "application":
        raise HTTPException(
            status_code=422, detail="Selected module is not a verified Android application module"
        )
    if module.get("variants") and normalized_variant.casefold() not in {
        str(variant).casefold() for variant in module["variants"]
    }:
        raise HTTPException(
            status_code=422,
            detail="Selected build variant was not found in this application module",
        )
    active = db.scalar(
        select(BuildJob).where(
            BuildJob.application_id == app.id,
            BuildJob.commit_sha == sha,
            BuildJob.module_path == payload.module_path,
            BuildJob.variant == normalized_variant,
            BuildJob.build_type == payload.artifact_type,
            BuildJob.status.in_(["queued", "running"]),
        )
    )
    if active:
        # Reuse only an identical request: a build with another signer must never be adopted.
        if bool(active.sign_release) != bool(payload.sign_release) or (
            active.signing_profile_id != payload.signing_profile_id
        ):
            raise HTTPException(
                status_code=409,
                detail="A build of this commit with a different signing configuration is already "
                "active; wait for it or cancel it",
            )
        return _build_json(active, db)
    attempts = (
        db.scalar(
            select(func.count())
            .select_from(BuildJob)
            .where(
                BuildJob.application_id == app.id,
                BuildJob.commit_sha == sha,
                BuildJob.module_path == payload.module_path,
                BuildJob.variant == normalized_variant,
                BuildJob.build_type == payload.artifact_type,
            )
        )
        or 0
    )
    if attempts >= 3:
        raise HTTPException(status_code=409, detail="Build retry limit reached for this commit")
    job = BuildJob(
        application_id=app.id,
        repository_connection_id=connection.id,
        branch=branch,
        commit_sha=sha,
        module_path=payload.module_path,
        variant=normalized_variant,
        build_type=payload.artifact_type,
        sign_release=payload.sign_release,
        signing_profile_id=signing_profile.id if signing_profile else None,
        attempt_index=attempts + 1,
    )
    db.add(job)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = db.scalar(
            select(BuildJob).where(
                BuildJob.application_id == app.id,
                BuildJob.commit_sha == sha,
                BuildJob.module_path == payload.module_path,
                BuildJob.variant == normalized_variant,
                BuildJob.build_type == payload.artifact_type,
                BuildJob.status.in_(["queued", "running"]),
            )
        )
        if existing:
            return _build_json(existing, db)
        raise HTTPException(status_code=409, detail="Build job could not be queued")
    db.refresh(job)
    return _build_json(job, db)


@router.get("/applications/{application_id}/builds")
def build_history(
    application_id: str, db: Session = Depends(get_db), _: str = Depends(current_user)
) -> list[dict]:
    _application(db, application_id)
    jobs = db.scalars(
        select(BuildJob)
        .where(BuildJob.application_id == application_id)
        .order_by(BuildJob.created_at.desc())
        .limit(50)
    )
    return [_build_json(job, db) for job in jobs]


@router.get("/applications/{application_id}/builds/{job_id}")
def build_status(
    application_id: str,
    job_id: str,
    db: Session = Depends(get_db),
    _: str = Depends(current_user),
) -> dict:
    job = db.scalar(
        select(BuildJob).where(BuildJob.application_id == application_id, BuildJob.id == job_id)
    )
    if job is None:
        raise HTTPException(status_code=404, detail="Build job not found")
    return _build_json(job, db)


@router.post("/applications/{application_id}/builds/{job_id}/cancel")
def cancel_build(
    application_id: str,
    job_id: str,
    db: Session = Depends(get_db),
    _: str = Depends(current_user),
) -> dict:
    job = db.scalar(
        select(BuildJob).where(BuildJob.application_id == application_id, BuildJob.id == job_id)
    )
    if job is None:
        raise HTTPException(status_code=404, detail="Build job not found")
    if job.status == "queued":
        changed = db.execute(
            update(BuildJob)
            .where(BuildJob.id == job.id, BuildJob.status == "queued")
            .values(
                status="cancelled",
                progress="Cancelled before execution",
                updated_at=datetime.now(UTC),
            )
        ).rowcount
    elif job.status == "running":
        changed = db.execute(
            update(BuildJob)
            .where(
                BuildJob.id == job.id,
                BuildJob.status == "running",
                BuildJob.worker_id == job.worker_id,
            )
            .values(
                cancel_requested=True,
                progress="Cancellation requested",
                updated_at=datetime.now(UTC),
            )
        ).rowcount
    else:
        raise HTTPException(status_code=409, detail="Only active build jobs can be cancelled")
    if changed != 1:
        db.rollback()
        raise HTTPException(
            status_code=409, detail="Build job changed while cancellation was requested"
        )
    db.commit()
    db.refresh(job)
    return _build_json(job, db)


@router.post(
    "/applications/{application_id}/builds/{job_id}/retry", status_code=status.HTTP_202_ACCEPTED
)
def retry_build(
    application_id: str,
    job_id: str,
    db: Session = Depends(get_db),
    _: str = Depends(current_user),
) -> dict:
    _real_application(db, application_id)
    previous = db.scalar(
        select(BuildJob).where(BuildJob.application_id == application_id, BuildJob.id == job_id)
    )
    if previous is None:
        raise HTTPException(status_code=404, detail="Build job not found")
    if previous.status not in ("failed", "cancelled"):
        raise HTTPException(
            status_code=409, detail="Only failed or cancelled builds can be retried"
        )
    attempts = (
        db.scalar(
            select(func.count())
            .select_from(BuildJob)
            .where(
                BuildJob.application_id == previous.application_id,
                BuildJob.commit_sha == previous.commit_sha,
                BuildJob.module_path == previous.module_path,
                BuildJob.variant == previous.variant,
                BuildJob.build_type == previous.build_type,
            )
        )
        or 0
    )
    if attempts >= 3:
        raise HTTPException(status_code=409, detail="Build retry limit reached for this commit")
    retry = BuildJob(
        application_id=previous.application_id,
        repository_connection_id=previous.repository_connection_id,
        branch=previous.branch,
        commit_sha=previous.commit_sha,
        module_path=previous.module_path,
        variant=previous.variant,
        build_type=previous.build_type,
        sign_release=previous.sign_release,
        signing_profile_id=previous.signing_profile_id,
        attempt_index=attempts + 1,
    )
    db.add(retry)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="Build retry could not be queued") from exc
    db.refresh(retry)
    return _build_json(retry, db)


def _build_json(job: BuildJob, db: Session) -> dict:
    artifacts = db.scalars(select(BuildArtifact).where(BuildArtifact.job_id == job.id))
    return {
        "id": job.id,
        "application_id": job.application_id,
        "branch": job.branch,
        "commit_sha": job.commit_sha,
        "module_path": job.module_path,
        "variant": job.variant,
        "artifact_type": job.build_type,
        "sign_release": job.sign_release,
        "signing_profile_id": job.signing_profile_id,
        "status": job.status,
        "progress": job.progress,
        "error_category": job.error_category,
        "error": job.error,
        "environment": job.environment,
        "log": job.log,
        "heartbeat_at": job.heartbeat_at,
        "artifacts": [
            {
                "id": item.id,
                "type": item.artifact_type,
                "sha256": item.sha256,
                "size_bytes": item.size_bytes,
                "signed": item.signed,
                "validation": item.validation,
            }
            for item in artifacts
        ],
    }


@router.get("/applications/{application_id}/builds/{job_id}/artifacts/{artifact_id}")
def download_build_artifact(
    application_id: str,
    job_id: str,
    artifact_id: str,
    db: Session = Depends(get_db),
    _: str = Depends(current_user),
) -> FileResponse:
    job = db.scalar(
        select(BuildJob).where(BuildJob.application_id == application_id, BuildJob.id == job_id)
    )
    artifact = db.scalar(
        select(BuildArtifact).where(BuildArtifact.job_id == job_id, BuildArtifact.id == artifact_id)
    )
    if job is None or artifact is None:
        raise HTTPException(status_code=404, detail="Build artifact not found")
    if not belongs_to_build(artifact.relative_path, application_id, job_id, artifact.sha256):
        raise HTTPException(
            status_code=409, detail="Artifact storage binding does not match this build"
        )
    try:
        artifact_path = verified_path(
            Path(settings.build_artifact_dir).expanduser(), artifact.relative_path, artifact.sha256
        )
    except (OSError, ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=409, detail="Artifact integrity check failed") from exc
    return FileResponse(
        artifact_path,
        media_type="application/octet-stream",
        filename=artifact_path.name,
    )


@router.get("/applications/{application_id}/analysis")
def analysis_history(
    application_id: str, db: Session = Depends(get_db), _: str = Depends(current_user)
) -> list[dict]:
    _application(db, application_id)
    jobs = db.scalars(
        select(AnalysisJob)
        .where(AnalysisJob.application_id == application_id)
        .order_by(AnalysisJob.created_at.desc())
        .limit(20)
    )
    result = []
    for job in jobs:
        report = db.scalar(select(AnalysisReport).where(AnalysisReport.job_id == job.id))
        result.append(_job_json(job, report))
    return result


@router.get("/applications/{application_id}/analysis/{job_id}")
def analysis_report(
    application_id: str, job_id: str, db: Session = Depends(get_db), _: str = Depends(current_user)
) -> dict:
    job = db.scalar(
        select(AnalysisJob).where(
            AnalysisJob.id == job_id, AnalysisJob.application_id == application_id
        )
    )
    if job is None:
        raise HTTPException(status_code=404, detail="Analysis job not found")
    report = db.scalar(select(AnalysisReport).where(AnalysisReport.job_id == job.id))
    return _job_json(job, report)


@router.post("/applications/{application_id}/analysis/{job_id}/cancel")
def cancel_analysis(
    application_id: str,
    job_id: str,
    db: Session = Depends(get_db),
    _: str = Depends(current_user),
) -> dict:
    job = db.scalar(
        select(AnalysisJob).where(
            AnalysisJob.application_id == application_id, AnalysisJob.id == job_id
        )
    )
    if job is None:
        raise HTTPException(status_code=404, detail="Analysis job not found")
    if job.status == "queued":
        job.status, job.progress = "cancelled", "Cancelled before execution"
    elif job.status == "running":
        job.cancel_requested = True
        job.progress = "Cancellation requested"
    else:
        raise HTTPException(status_code=409, detail="Only active analysis jobs can be cancelled")
    db.commit()
    db.refresh(job)
    return _job_json(job)


@router.post(
    "/applications/{application_id}/workflows/mock-publish",
    response_model=WorkflowRead,
    status_code=status.HTTP_202_ACCEPTED,
)
def run_mock_workflow(
    application_id: str,
    payload: WorkflowStart,
    db: Session = Depends(get_db),
    _: str = Depends(current_user),
) -> WorkflowRun:
    app = db.get(Application, application_id)
    if app is None:
        raise HTTPException(status_code=404, detail="Application not found")
    try:
        return start_mock_workflow(db, app, payload.idempotency_key, payload.mode)
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except IntegrityError as exc:
        db.rollback()
        existing = db.scalar(
            select(WorkflowRun)
            .where(
                WorkflowRun.application_id == application_id,
                WorkflowRun.idempotency_key == payload.idempotency_key,
            )
            .options(selectinload(WorkflowRun.steps), selectinload(WorkflowRun.approvals))
        )
        if existing:
            try:
                return start_mock_workflow(db, app, payload.idempotency_key, payload.mode)
            except ValueError as mismatch:
                raise HTTPException(status_code=409, detail=str(mismatch)) from mismatch
        raise HTTPException(status_code=409, detail="Workflow could not be created") from exc


@router.get("/workflows/{workflow_id}", response_model=WorkflowRead)
def get_workflow(
    workflow_id: str, db: Session = Depends(get_db), _: str = Depends(current_user)
) -> WorkflowRun:
    run = db.scalar(
        select(WorkflowRun)
        .where(WorkflowRun.id == workflow_id)
        .options(selectinload(WorkflowRun.steps), selectinload(WorkflowRun.approvals))
    )
    if run is None:
        raise HTTPException(status_code=404, detail="Workflow not found")
    return run


@router.post("/workflows/{workflow_id}/approvals/{approval_id}", response_model=WorkflowRead)
def approve_workflow(
    workflow_id: str,
    approval_id: str,
    payload: ApprovalDecision,
    db: Session = Depends(get_db),
    decided_by: str = Depends(current_user),
) -> WorkflowRun:
    run = db.scalar(
        select(WorkflowRun)
        .where(WorkflowRun.id == workflow_id)
        .options(selectinload(WorkflowRun.steps), selectinload(WorkflowRun.approvals))
    )
    approval = db.scalar(
        select(Approval).where(Approval.id == approval_id, Approval.workflow_id == workflow_id)
    )
    if run is None or approval is None:
        raise HTTPException(status_code=404, detail="Workflow or approval not found")
    if not decide_approval(db, run, approval, payload.approved, decided_by):
        raise HTTPException(status_code=409, detail="Approval has already been decided")
    return db.scalar(
        select(WorkflowRun)
        .where(WorkflowRun.id == workflow_id)
        .options(selectinload(WorkflowRun.steps), selectinload(WorkflowRun.approvals))
        .execution_options(populate_existing=True)
    )


def _listing_profile_json(profile: GameProfile) -> dict:
    return {
        "id": profile.id,
        "application_id": profile.application_id,
        "source_commit_sha": profile.source_commit_sha,
        "analysis_report_id": profile.analysis_report_id,
        "facts": profile.facts,
        "updated_at": profile.updated_at.isoformat(),
    }


def _ensure_game_profile(db: Session, application: Application) -> GameProfile:
    profile = db.scalar(select(GameProfile).where(GameProfile.application_id == application.id))
    report = db.scalar(
        select(AnalysisReport)
        .where(AnalysisReport.application_id == application.id, real_evidence_filter(application))
        .order_by(AnalysisReport.created_at.desc())
    )
    if profile is not None and profile.analysis_report_id == (report.id if report else None):
        return profile
    prior_facts = profile.facts if profile is not None else {}
    facts: dict[str, dict] = {
        "application_name": {"value": application.name, "status": "inferred", "evidence": "Workspace name; confirm the public game title.", "source": "application record"},
        "package_name": {"value": application.package_name, "status": "verified" if application.package_name else "unknown", "evidence": "Stored package identifier from static analysis." if application.package_name else None, "source": "analysis" if application.package_name else None},
    }
    source_sha = None
    report_id = None
    if report:
        job = db.get(AnalysisJob, report.job_id)
        source_sha = report.commit_sha
        report_id = report.id
        aliases = {
            "application_name": "application_name", "application_id": "package_name",
            "version_name": "version_name", "version_code": "version_code",
            "compose": "compose", "min_sdk": "min_sdk", "target_sdk": "target_sdk",
            "permissions": "permissions", "dependencies": "dependencies",
        }
        # The analyzer nests scalar facts under "summary" and reports permissions and
        # dependencies as top-level lists; older records stored flat fact dictionaries.
        nested = report.summary.get("summary")
        fields = {**report.summary, **(nested if isinstance(nested, dict) else {})}
        for list_key, label in (("permissions", "permission"), ("dependencies", "category")):
            items = report.summary.get(list_key)
            if isinstance(items, list):
                names = sorted({str(item.get(label)) for item in items if isinstance(item, dict) and item.get(label)})
                fields[list_key] = {
                    "value": ", ".join(names) if names else "none detected",
                    "verification_status": "verified" if names else "inferred",
                    "evidence": f"{len(items)} statically detected {list_key}",
                    "source_file": "static analysis",
                }
        for source_key, dest_key in aliases.items():
            value = fields.get(source_key)
            if not isinstance(value, dict) or not value:
                continue
            raw = value.get("value")
            verify = value.get("verification_status", "unknown")
            facts[dest_key] = {
                "value": None if raw is None else str(raw),
                "status": "verified" if verify == "verified" else "inferred" if verify == "inferred" else "unknown",
                "evidence": value.get("evidence"),
                "source": value.get("source_file"),
            }
        if job is not None:
            facts["analysis_branch"] = {"value": job.branch, "status": "verified", "evidence": "Exact source commit recorded by Android analysis.", "source": "analysis job"}
    for key in KNOWN_FACTS:
        facts.setdefault(key, {"value": None, "status": "unknown", "evidence": None, "source": None})
    for fact in facts.values():
        if fact.get("value") is not None:
            fact["value"] = redact_secrets(str(fact["value"]), limit=2000)
        if fact.get("evidence") is not None:
            fact["evidence"] = redact_secrets(str(fact["evidence"]), limit=1000)
        if fact.get("source") is not None:
            fact["source"] = redact_secrets(str(fact["source"]), limit=500)
    for key, prior in prior_facts.items():
        if key in facts and prior.get("status") == "user_confirmed" and facts[key].get("status") != "verified":
            facts[key] = {**prior, "status": "inferred", "evidence": "Prior confirmation predates the latest analyzed commit; reconfirm before use."}
            if profile is not None:
                old_feature = db.scalar(select(ConfirmedApplicationFeature).where(
                    ConfirmedApplicationFeature.profile_id == profile.id,
                    ConfirmedApplicationFeature.feature_key == key,
                ))
                if old_feature is not None:
                    old_feature.status = "inferred"
                    old_feature.confirmed_by = None
                    old_feature.confirmed_at = None
    if profile is None:
        profile = GameProfile(application_id=application.id, source_commit_sha=source_sha,
                              analysis_report_id=report_id, facts=facts)
        db.add(profile)
    else:
        profile.source_commit_sha = source_sha
        profile.analysis_report_id = report_id
        profile.facts = facts
    db.flush()
    return profile


def _listing_version_json(version: StoreListingVersion, findings: list[ListingValidationFinding] | None = None) -> dict:
    return {
        "id": version.id,
        "version_number": version.version_number,
        "locale": version.locale,
        "content": version.content,
        "approved": version.approved_at is not None,
        "approved_by": version.approved_by,
        "created_at": version.created_at.isoformat(),
        "application_id": version.application_id,
        "source_commit_sha": version.source_commit_sha,
        "analysis_report_id": version.analysis_report_id,
        "confirmed_facts_snapshot": version.confirmed_facts_snapshot,
        "provider_facts_snapshot": version.provider_facts_snapshot,
        "provider": version.provider,
        "model": version.model,
        "prompt_version": version.prompt_version,
        "content_sha256": version.content_sha256,
        "provenance_verified": version.provenance_verified,
        "findings": [
            {"severity": finding.severity, "code": finding.code, "message": finding.message, "field_name": finding.field_name}
            for finding in (findings or [])
        ],
    }


def _generation_job_json(job: AIGenerationJob) -> dict:
    return {"id": job.id, "status": job.status, "mode": job.mode, "model": job.model,
            "input_tokens": job.input_tokens, "output_tokens": job.output_tokens,
            "cost_usd": job.cost_usd, "cost_is_estimate": job.cost_is_estimate,
            "usage_reported": job.usage_reported, "error": job.error,
            "created_at": job.created_at.isoformat()}


# Set by the orchestrator for one paid generation: the exact authorized scope. The route
# re-verifies it against the facts it is about to send, immediately before reserving budget
# and calling the provider, so an edit after approval can never reach a paid call.
PAID_GENERATION_SCOPE: ContextVar[dict | None] = ContextVar("paid_generation_scope", default=None)


def listing_input_fingerprint(facts: dict, commit_sha: str | None) -> str:
    return hashlib.sha256(
        json.dumps({"facts": facts, "commit": commit_sha}, sort_keys=True).encode()
    ).hexdigest()


def _verify_paid_scope(facts: dict, commit_sha: str | None, model: str) -> None:
    scope = PAID_GENERATION_SCOPE.get()
    if scope is None:
        return
    if (
        listing_input_fingerprint(facts, commit_sha) != scope["input_fingerprint"]
        or commit_sha != scope["commit_sha"]
        or model != scope["model"]
        or float(settings.ai_max_generation_cost_usd) > float(scope["max_cost_usd"]) + 1e-9
    ):
        raise HTTPException(
            status_code=409,
            detail="Paid generation inputs, model or cost ceiling changed after authorization",
        )


def _generation_replay(db: Session, key: str, fingerprint: str) -> dict | None:
    try:
        existing_job = idempotent_job(db, key, fingerprint)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail="Idempotency key was already used for a different listing request") from exc
    if existing_job is None:
        return None
    existing_version = db.scalar(select(StoreListingVersion).where(StoreListingVersion.job_id == existing_job.id))
    if existing_job.status == "completed" and existing_version is not None:
        findings = list(db.scalars(select(ListingValidationFinding).where(ListingValidationFinding.version_id == existing_version.id)))
        return {"job": _generation_job_json(existing_job), "draft_id": existing_version.draft_id,
                "version": _listing_version_json(existing_version, findings)}
    raise HTTPException(status_code=409, detail="A generation with this idempotency key is already in progress or failed")


def _listing_hash(content: dict) -> str:
    canonical = json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _allocate_listing_version(db: Session, draft_id: str) -> int:
    allocated = db.scalar(update(StoreListingDraft).where(StoreListingDraft.id == draft_id)
                          .values(next_version_number=StoreListingDraft.next_version_number + 1)
                          .returning(StoreListingDraft.next_version_number))
    if allocated is None:
        raise HTTPException(status_code=409, detail="Could not allocate listing version")
    return allocated - 1


def _recover_abandoned_generations(db: Session) -> None:
    """Settle expired provider reservations once after a worker/server interruption."""
    recover_expired_reservations(db)


@router.get("/applications/{application_id}/store-listing/profile")
def get_store_listing_profile(
    application_id: str, db: Session = Depends(get_db), _: str = Depends(current_user)
) -> dict:
    profile = _ensure_game_profile(db, _application(db, application_id))
    db.commit()
    return _listing_profile_json(profile)


@router.put("/applications/{application_id}/store-listing/profile")
def update_store_listing_profile(
    application_id: str,
    payload: GameProfileUpdate,
    db: Session = Depends(get_db),
    confirmed_by: str = Depends(current_user),
) -> dict:
    profile = _ensure_game_profile(db, _application(db, application_id))
    facts = dict(profile.facts)
    for key, item in payload.facts.items():
        if key not in KNOWN_FACTS:
            raise HTTPException(status_code=422, detail=f"Unsupported game fact: {key}")
        if item.status == "verified":
            raise HTTPException(status_code=422, detail="Verified status is assigned only from static evidence")
        allowed_values = TYPED_FEATURE_VALUES.get(key)
        if item.status == "user_confirmed" and allowed_values and item.value not in allowed_values:
            raise HTTPException(status_code=422, detail=f"{key} must use one of the supported typed feature values")
        if profile.facts.get(key, {}).get("status") == "verified":
            continue
        fact = item.model_dump()
        if fact.get("value") is not None:
            fact["value"] = redact_secrets(fact["value"], limit=2000)
        if fact.get("evidence") is not None:
            fact["evidence"] = redact_secrets(fact["evidence"], limit=1000)
        fact["source"] = "human confirmation" if item.status == "user_confirmed" else redact_secrets(item.source or "", limit=500) or None
        if item.status == "user_confirmed":
            fact["confirmed_by"] = confirmed_by
            fact["confirmed_at"] = datetime.now(UTC).isoformat()
        facts[key] = fact
        existing = db.scalar(select(ConfirmedApplicationFeature).where(
            ConfirmedApplicationFeature.profile_id == profile.id,
            ConfirmedApplicationFeature.feature_key == key,
        ))
        if existing is None:
            existing = ConfirmedApplicationFeature(profile_id=profile.id, feature_key=key)
            db.add(existing)
        existing.value = item.value
        existing.status = item.status
        existing.evidence = item.evidence
        existing.confirmed_by = confirmed_by if item.status == "user_confirmed" else None
        existing.confirmed_at = datetime.now(UTC) if item.status == "user_confirmed" else None
    profile.facts = facts
    db.commit()
    db.refresh(profile)
    return _listing_profile_json(profile)


@router.get("/applications/{application_id}/store-listing")
def list_store_listings(
    application_id: str, db: Session = Depends(get_db), _: str = Depends(current_user)
) -> dict:
    _recover_abandoned_generations(db)
    _application(db, application_id)
    drafts = list(db.scalars(select(StoreListingDraft).where(
        StoreListingDraft.application_id == application_id
    ).order_by(StoreListingDraft.updated_at.desc())))
    output = []
    for draft in drafts:
        versions = list(db.scalars(select(StoreListingVersion).where(
            StoreListingVersion.draft_id == draft.id
        ).order_by(StoreListingVersion.version_number.desc())))
        output.append({"draft_id": draft.id, "source_commit_sha": draft.source_commit_sha,
                       "model": draft.model, "status": draft.status,
                       "versions": [_listing_version_json(version, list(db.scalars(select(ListingValidationFinding).where(ListingValidationFinding.version_id == version.id)))) for version in versions]})
    now_month = month_key()
    usage = db.get(AIUsageMonth, now_month)
    return {"drafts": output, "mode": settings.ai_mode,
            "model": settings.openai_model if settings.ai_mode == "openai" else "mock",
            "month": now_month, "spent_usd": usage.spent_usd if usage else 0.0,
            "reserved_usd": usage.reserved_usd if usage else 0.0,
            "monthly_budget_usd": settings.ai_monthly_budget_usd,
            "jobs": [
                {"id": job.id, "status": job.status, "mode": job.mode, "model": job.model,
                 "input_tokens": job.input_tokens, "output_tokens": job.output_tokens,
                 "cost_usd": job.cost_usd, "cost_is_estimate": job.cost_is_estimate,
                 "usage_reported": job.usage_reported,
                 "error": job.error, "created_at": job.created_at.isoformat()}
                for job in db.scalars(select(AIGenerationJob).where(
                    AIGenerationJob.application_id == application_id
                ).order_by(AIGenerationJob.created_at.desc()).limit(20))
            ]}


@router.post("/applications/{application_id}/store-listing/generate", status_code=status.HTTP_201_CREATED)
def generate_store_listing(
    application_id: str,
    payload: ListingGenerate,
    db: Session = Depends(get_db),
    _: str = Depends(current_user),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
) -> dict:
    _recover_abandoned_generations(db)
    application = _application(db, application_id)
    profile = _ensure_game_profile(db, application)
    facts = confirmed_facts(profile.facts)
    if not facts.get("application_name"):
        raise HTTPException(status_code=409, detail="Confirm the game name before generating a listing")
    mode = settings.ai_mode
    model = settings.openai_model if mode == "openai" else "mock"
    month = month_key()
    if mode == "mock" and payload.locale not in ("en-US", "en-GB"):
        raise HTTPException(status_code=422, detail="Mock generation currently supports English locales only")
    supplied_key = idempotency_key or os.urandom(16).hex()
    stored_key = hashlib.sha256(f"{application.id}:{supplied_key}".encode()).hexdigest()
    request_fingerprint = _listing_hash({"locale": payload.locale, "facts": facts, "mode": mode, "model": model})
    # Freeze the exact provenance before any network request; subsequent profile edits cannot
    # change the source facts attached to the listing produced by this provider call.
    profile_snapshot = json.loads(json.dumps(profile.facts))
    snapshot_commit_sha = profile.source_commit_sha
    snapshot_report_id = profile.analysis_report_id
    replay = _generation_replay(db, stored_key, request_fingerprint)
    if replay is not None:
        return replay
    reservation = 0.0
    if mode == "openai":
        _verify_paid_scope(facts, profile.source_commit_sha, model)
        if settings.openai_api_key is None:
            raise HTTPException(status_code=503, detail="OpenAI mode is selected but OPENAI_API_KEY is not configured")
        serialized_size = len(json.dumps({"locale": payload.locale, "confirmed_game_facts": facts}, ensure_ascii=False))
        reservation = estimate_generation_cost(max(1, serialized_size), 3000, model) * (settings.ai_max_retries + 1)
        if reservation > settings.ai_max_generation_cost_usd:
            raise HTTPException(status_code=429, detail="Estimated generation cost exceeds the per-generation limit")
        if not reserve_monthly_budget(db, month, reservation, settings.ai_monthly_budget_usd):
            db.rollback()
            raise HTTPException(status_code=429, detail="Monthly AI generation budget is exhausted")
    job = AIGenerationJob(
        application_id=application.id, profile_id=profile.id,
        source_commit_sha=profile.source_commit_sha, analysis_report_id=profile.analysis_report_id,
        model=model, mode=mode, prompt_version=PROMPT_VERSION, status="running",
        idempotency_key=stored_key, reservation_usd=reservation,
        request_fingerprint=request_fingerprint,
        reservation_month=month if mode == "openai" else None,
        reservation_owner=os.urandom(16).hex(),
        reservation_expires_at=datetime.now(UTC) + timedelta(seconds=settings.ai_timeout_seconds * (settings.ai_max_retries + 1) + 60),
    )
    db.add(job)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        replay = _generation_replay(db, stored_key, request_fingerprint)
        if replay is not None:
            return replay
        raise HTTPException(status_code=409, detail="Generation idempotency reservation conflicted; retry with the same key") from None
    db.refresh(job)
    reservation_owner = job.reservation_owner
    input_tokens = output_tokens = 0
    provider_invoked = False
    try:
        if mode == "openai":
            provider_invoked = True
            content, input_tokens, output_tokens = generate_openai(facts, payload.locale)
        else:
            content = mock_listing(facts)
            input_tokens = output_tokens = 0
        content = sanitize_listing(content)
        findings = validate_listing(content, profile_snapshot)
        draft = db.scalar(select(StoreListingDraft).where(
            StoreListingDraft.application_id == application.id
        ).order_by(StoreListingDraft.updated_at.desc()))
        if draft is None:
            draft = StoreListingDraft(
                application_id=application.id, profile_id=profile.id,
                source_commit_sha=profile.source_commit_sha,
                analysis_report_id=profile.analysis_report_id, model=model,
                prompt_version=PROMPT_VERSION, status="draft",
            )
            db.add(draft)
            db.flush()
        else:
            draft.profile_id = profile.id
            draft.source_commit_sha = profile.source_commit_sha
            draft.analysis_report_id = profile.analysis_report_id
            draft.model = model
            draft.prompt_version = PROMPT_VERSION
        version_number = _allocate_listing_version(db, draft.id)
        version = StoreListingVersion(
            draft_id=draft.id, job_id=job.id, version_number=version_number,
            locale=payload.locale, content=content.model_dump(), application_id=application.id,
            source_commit_sha=snapshot_commit_sha, analysis_report_id=snapshot_report_id,
            confirmed_facts_snapshot=profile_snapshot, provenance_verified=True, provider=mode, model=model,
            provider_facts_snapshot=json.loads(json.dumps(facts)),
            prompt_version=PROMPT_VERSION, content_sha256=_listing_hash(content.model_dump()),
        )
        db.add(version)
        db.flush()
        for finding in findings:
            db.add(ListingValidationFinding(version_id=version.id, **finding))
        db.add(StoreListingLocalization(version_id=version.id, locale=payload.locale,
                                        content=content.model_dump(), status="draft"))
        usage_reported = mode == "openai" and (input_tokens > 0 or output_tokens > 0)
        reported_estimate = (estimate_generation_cost(input_tokens, output_tokens, model)
                             * (settings.ai_max_retries + 1)) if usage_reported else 0.0
        cost = max(reservation, reported_estimate) if mode == "openai" and not usage_reported else reported_estimate
        if mode == "openai" and usage_reported:
            cost = reported_estimate
        if cost > settings.ai_max_generation_cost_usd:
            raise RuntimeError("Actual generation cost exceeded configured per-generation limit")
        now = datetime.now(UTC)
        settled = db.execute(update(AIGenerationJob).where(
            AIGenerationJob.id == job.id, AIGenerationJob.status == "running",
            AIGenerationJob.reservation_owner == reservation_owner,
            (AIGenerationJob.reservation_expires_at.is_(None) | (AIGenerationJob.reservation_expires_at >= now)),
        ).values(status="completed", input_tokens=input_tokens, output_tokens=output_tokens,
                 cost_usd=cost, cost_is_estimate=mode == "openai", usage_reported=usage_reported,
                 completed_at=now, reservation_usd=0.0, reservation_owner=None,
                 reservation_expires_at=None).execution_options(synchronize_session=False)).rowcount
        if settled != 1:
            db.rollback()
            raise HTTPException(status_code=409, detail="Generation reservation expired or was recovered; result was discarded")
        if mode == "openai":
            settle_monthly_budget(db, month, reservation, cost)
        record_usage(db, job, month, input_tokens, output_tokens, cost, estimated=mode == "openai")
        db.commit()
        db.refresh(job)
        db.refresh(version)
        persisted_findings = list(db.scalars(select(ListingValidationFinding).where(ListingValidationFinding.version_id == version.id)))
        return {"job": _generation_job_json(job),
                "draft_id": draft.id, "version": _listing_version_json(version, persisted_findings)}
    except Exception as exc:
        db.rollback()
        failed = db.get(AIGenerationJob, job.id)
        failure_cost = (
            max(reservation, estimate_generation_cost(input_tokens, output_tokens, model)
                * (settings.ai_max_retries + 1))
            if provider_invoked else 0.0
        )
        owned = db.execute(update(AIGenerationJob).where(
            AIGenerationJob.id == job.id, AIGenerationJob.status == "running",
            AIGenerationJob.reservation_owner == reservation_owner,
        ).values(status="failed", error="Generation failed; check AI configuration and retry.",
                 completed_at=datetime.now(UTC), input_tokens=input_tokens, output_tokens=output_tokens,
                 cost_usd=failure_cost,
                 cost_is_estimate=provider_invoked, usage_reported=provider_invoked and bool(input_tokens or output_tokens),
                 reservation_usd=0.0, reservation_owner=None, reservation_expires_at=None)
                              .execution_options(synchronize_session=False)).rowcount
        if failed and owned == 1:
            record_usage(db, job, month, input_tokens, output_tokens, failure_cost,
                         estimated=failed.cost_is_estimate)
            if mode == "openai" and reservation:
                settle_monthly_budget(db, month, reservation, failure_cost)
            db.commit()
        if isinstance(exc, HTTPException):
            raise
        raise HTTPException(status_code=502, detail="Listing generation failed; no listing was published") from exc


@router.put("/applications/{application_id}/store-listing/versions/{version_id}")
def edit_store_listing(
    application_id: str, version_id: str, payload: ListingEdit,
    db: Session = Depends(get_db), _: str = Depends(current_user),
) -> dict:
    version = db.scalar(select(StoreListingVersion).join(StoreListingDraft).where(
        StoreListingVersion.id == version_id, StoreListingDraft.application_id == application_id
    ))
    if version is None:
        raise HTTPException(status_code=404, detail="Listing version not found")
    if version.approved_at is not None:
        raise HTTPException(status_code=409, detail="Approved versions are immutable; create a new draft version")
    try:
        content = sanitize_listing(ListingContent.model_validate(payload.model_dump()))
    except ValidationError as exc:
        raise HTTPException(
            status_code=422,
            detail="Listing content exceeds store limits: " + "; ".join(
                f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}" for error in exc.errors()[:6]
            ),
        ) from exc
    profile = db.get(GameProfile, db.get(StoreListingDraft, version.draft_id).profile_id)
    serialized = content.model_dump()
    digest = _listing_hash(serialized)
    saved = db.execute(update(StoreListingVersion).where(
        StoreListingVersion.id == version.id, StoreListingVersion.approved_at.is_(None)
    ).values(content=serialized, content_sha256=digest).execution_options(synchronize_session=False)).rowcount
    if saved != 1:
        db.rollback()
        raise HTTPException(status_code=409, detail="Listing version was approved concurrently")
    version.content, version.content_sha256 = serialized, digest
    db.query(ListingValidationFinding).filter_by(version_id=version.id).delete()
    findings = validate_listing(content, profile.facts)
    for finding in findings:
        db.add(ListingValidationFinding(version_id=version.id, **finding))
    localization = db.scalar(select(StoreListingLocalization).where(StoreListingLocalization.version_id == version.id))
    if localization:
        localization.content, localization.status = content.model_dump(), "draft"
    db.commit()
    return _listing_version_json(version, list(db.scalars(select(ListingValidationFinding).where(ListingValidationFinding.version_id == version.id))))


@router.post("/applications/{application_id}/store-listing/versions/{version_id}/approve")
def approve_store_listing(
    application_id: str, version_id: str, payload: ListingApprovalRequest,
    db: Session = Depends(get_db), approved_by: str = Depends(current_user),
) -> dict:
    version = db.scalar(select(StoreListingVersion).join(StoreListingDraft).where(
        StoreListingVersion.id == version_id, StoreListingDraft.application_id == application_id
    ))
    if version is None:
        raise HTTPException(status_code=404, detail="Listing version not found")
    if version.approved_at is not None:
        raise HTTPException(status_code=409, detail="Listing version is already approved")
    if _listing_hash(version.content) != version.content_sha256 or payload.content_sha256 != version.content_sha256:
        raise HTTPException(status_code=409, detail="Listing content changed; reload and review the saved version")
    application = _application(db, application_id)
    profile = _ensure_game_profile(db, application)
    if profile.source_commit_sha != version.source_commit_sha or profile.analysis_report_id != version.analysis_report_id:
        raise HTTPException(status_code=409, detail="The analyzed source commit changed; create a new listing version")
    content = ListingContent.model_validate(version.content)
    current_findings = validate_listing(content, profile.facts)
    if any(item["severity"] == "error" for item in current_findings):
        raise HTTPException(status_code=409, detail="Resolve validation errors against current confirmed facts before approval")
    warnings = [item for item in current_findings if item["severity"] == "warning"]
    if warnings and not payload.acknowledge_warnings:
        raise HTTPException(status_code=409, detail="Acknowledge the current validation warnings before approval")
    db.query(ListingValidationFinding).filter_by(version_id=version.id).delete()
    for finding in current_findings:
        db.add(ListingValidationFinding(version_id=version.id, **finding))
    blockers = db.scalar(select(func.count()).select_from(ListingValidationFinding).where(
        ListingValidationFinding.version_id == version.id, ListingValidationFinding.severity == "error"
    )) or 0
    if blockers:
        raise HTTPException(status_code=409, detail="Resolve validation errors before approval")
    now = datetime.now(UTC)
    changed = db.execute(update(StoreListingVersion).where(
        StoreListingVersion.id == version.id, StoreListingVersion.approved_at.is_(None),
        StoreListingVersion.content_sha256 == payload.content_sha256,
    ).values(approved_at=now, approved_by=approved_by)).rowcount
    if changed != 1:
        db.rollback()
        raise HTTPException(status_code=409, detail="Listing version was approved concurrently")
    db.add(StoreListingApproval(version_id=version.id, approved_by=approved_by, approved_at=now, content_sha256=version.content_sha256))
    db.commit()
    return _listing_version_json(version, list(db.scalars(select(ListingValidationFinding).where(ListingValidationFinding.version_id == version.id))))


@router.post("/applications/{application_id}/store-listing/versions/{version_id}/new-version", status_code=status.HTTP_201_CREATED)
def create_listing_version(
    application_id: str, version_id: str, payload: ListingEdit,
    db: Session = Depends(get_db), _: str = Depends(current_user),
) -> dict:
    source = db.scalar(select(StoreListingVersion).where(
        StoreListingVersion.id == version_id, StoreListingVersion.application_id == application_id
    ))
    if source is None:
        raise HTTPException(status_code=404, detail="Listing version not found")
    content = sanitize_listing(ListingContent.model_validate(payload.model_dump()))
    draft = db.get(StoreListingDraft, source.draft_id)
    version_number = _allocate_listing_version(db, draft.id)
    version = StoreListingVersion(
        draft_id=draft.id, job_id=None, version_number=version_number, locale=source.locale,
        content=content.model_dump(), application_id=source.application_id,
        source_commit_sha=source.source_commit_sha, analysis_report_id=source.analysis_report_id,
        confirmed_facts_snapshot=json.loads(json.dumps(source.confirmed_facts_snapshot)),
        provider_facts_snapshot=json.loads(json.dumps(source.provider_facts_snapshot)) if source.provider_facts_snapshot else None,
        provider=source.provider, model=source.model, prompt_version=source.prompt_version,
        content_sha256=_listing_hash(content.model_dump()), provenance_verified=source.provenance_verified,
    )
    db.add(version)
    db.flush()
    profile = db.get(GameProfile, draft.profile_id)
    findings = validate_listing(content, profile.facts)
    for finding in findings:
        db.add(ListingValidationFinding(version_id=version.id, **finding))
    db.add(StoreListingLocalization(version_id=version.id, locale=version.locale, content=version.content, status="draft"))
    db.commit()
    return _listing_version_json(version, list(db.scalars(select(ListingValidationFinding).where(ListingValidationFinding.version_id == version.id))))


@router.get("/applications/{application_id}/store-listing/versions/{version_id}/export")
def export_store_listing(
    application_id: str, version_id: str,
    db: Session = Depends(get_db), _: str = Depends(current_user),
) -> dict:
    version = db.scalar(select(StoreListingVersion).join(StoreListingDraft).where(
        StoreListingVersion.id == version_id, StoreListingDraft.application_id == application_id
    ))
    if version is None:
        raise HTTPException(status_code=404, detail="Listing version not found")
    return {"application_id": version.application_id, "source_commit_sha": version.source_commit_sha,
            "analysis_report_id": version.analysis_report_id, "model": version.model,
            "provider": version.provider, "prompt_version": version.prompt_version,
            "confirmed_facts_snapshot": version.confirmed_facts_snapshot,
        "provider_facts_snapshot": version.provider_facts_snapshot,
            "content_sha256": version.content_sha256,
            "version": _listing_version_json(version, list(db.scalars(select(ListingValidationFinding).where(ListingValidationFinding.version_id == version.id)))),
            "published": False}

