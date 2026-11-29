import hashlib
import json
import os
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from fastapi.responses import FileResponse
from sqlalchemy import case, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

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
from backend.builds.artifacts import belongs_to_build, verified_path
from backend.builds.environment import detect_environment
from backend.builds.signing import (
    generate_keystore,
    inspect_keystore,
    reject_symlink_components,
    secure_signing_path,
)
from backend.database.db import get_db
from backend.database.models import (
    AIGenerationJob,
    AIUsageMonth,
    AIUsageRecord,
    AnalysisJob,
    AnalysisReport,
    Application,
    Approval,
    BuildArtifact,
    BuildJob,
    ConfirmedApplicationFeature,
    GameProfile,
    ListingValidationFinding,
    RepositoryConnection,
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
from backend.security.secrets import redact_secrets
from backend.settings import settings

router = APIRouter()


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


@router.post("/applications", response_model=ApplicationRead, status_code=status.HTTP_201_CREATED)
def create_application(
    payload: ApplicationCreate,
    db: Session = Depends(get_db),
    _: str = Depends(current_user),
) -> Application:
    app = Application(name=payload.name, repository_url=str(payload.repository_url))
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
    app = _application(db, application_id)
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
    app = _application(db, application_id)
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
    app = _application(db, application_id)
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
        "report": report.summary if report else None,
    }


@router.get("/build-environment")
def build_environment(_: str = Depends(current_user)) -> dict:
    return detect_environment()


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
    if not os.getenv(payload.store_password_env) or not os.getenv(payload.key_password_env):
        raise HTTPException(
            status_code=422, detail="Referenced signing secrets must be configured on the backend"
        )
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
                temporary, profile.key_alias, profile.store_password_env, profile.key_password_env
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
            path, profile.key_alias, profile.store_password_env, profile.key_password_env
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


@router.post("/applications/{application_id}/builds", status_code=status.HTTP_202_ACCEPTED)
def start_build(
    application_id: str,
    payload: BuildStart,
    db: Session = Depends(get_db),
    _: str = Depends(current_user),
) -> dict:
    app = _application(db, application_id)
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
            or not os.getenv(signing_profile.store_password_env)
            or not os.getenv(signing_profile.key_password_env)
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
        .where(AnalysisReport.application_id == application.id)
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
        for source_key, dest_key in aliases.items():
            value = report.summary.get(source_key)
            if not value:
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
        "provider": version.provider,
        "model": version.model,
        "prompt_version": version.prompt_version,
        "content_sha256": version.content_sha256,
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


def _generation_replay(db: Session, key: str, fingerprint: str) -> dict | None:
    existing_job = db.scalar(select(AIGenerationJob).where(AIGenerationJob.idempotency_key == key))
    if existing_job is None:
        return None
    if existing_job.request_fingerprint != fingerprint:
        raise HTTPException(status_code=409, detail="Idempotency key was already used for a different listing request")
    existing_version = db.scalar(select(StoreListingVersion).where(StoreListingVersion.job_id == existing_job.id))
    if existing_job.status == "completed" and existing_version is not None:
        findings = list(db.scalars(select(ListingValidationFinding).where(ListingValidationFinding.version_id == existing_version.id)))
        return {"job": _generation_job_json(existing_job), "draft_id": existing_version.draft_id,
                "version": _listing_version_json(existing_version, findings)}
    raise HTTPException(status_code=409, detail="A generation with this idempotency key is already in progress or failed")


def _listing_hash(content: dict) -> str:
    canonical = json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _recover_abandoned_generations(db: Session) -> None:
    """Settle expired provider reservations once after a worker/server interruption."""
    now = datetime.now(UTC)
    jobs = list(db.scalars(select(AIGenerationJob).where(
        AIGenerationJob.status == "running",
        AIGenerationJob.reservation_expires_at.is_not(None),
        AIGenerationJob.reservation_expires_at < now,
    )))
    for job in jobs:
        amount = job.reservation_usd
        changed = db.execute(update(AIGenerationJob).where(
            AIGenerationJob.id == job.id, AIGenerationJob.status == "running",
            AIGenerationJob.reservation_expires_at < now,
        ).values(status="failed", error="Generation lease expired; estimated reserved cost was retained.",
                 completed_at=now, cost_usd=amount, cost_is_estimate=True, usage_reported=False,
                 reservation_usd=0.0, reservation_owner=None, reservation_expires_at=None)
                            .execution_options(synchronize_session=False)).rowcount
        if changed != 1:
            continue
        if amount and job.reservation_month:
            db.execute(update(AIUsageMonth).where(AIUsageMonth.month == job.reservation_month).values(
                reserved_usd=case((AIUsageMonth.reserved_usd < amount, 0.0), else_=AIUsageMonth.reserved_usd - amount),
                spent_usd=AIUsageMonth.spent_usd + amount,
            ).execution_options(synchronize_session=False))
            db.add(AIUsageRecord(job_id=job.id, month=job.reservation_month, model=job.model,
                                 input_tokens=0, output_tokens=0, cost_usd=amount,
                                 mode=job.mode, cost_is_estimate=True))
        db.commit()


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
    replay = _generation_replay(db, stored_key, request_fingerprint)
    if replay is not None:
        return replay
    reservation = 0.0
    if mode == "openai":
        if settings.openai_api_key is None:
            raise HTTPException(status_code=503, detail="OpenAI mode is selected but OPENAI_API_KEY is not configured")
        serialized_size = len(json.dumps({"locale": payload.locale, "confirmed_game_facts": facts}, ensure_ascii=False))
        reservation = estimate_generation_cost(max(1, serialized_size), 3000, model) * (settings.ai_max_retries + 1)
        if reservation > settings.ai_max_generation_cost_usd:
            raise HTTPException(status_code=429, detail="Estimated generation cost exceeds the per-generation limit")
        if db.get(AIUsageMonth, month) is None:
            db.add(AIUsageMonth(month=month, reserved_usd=0.0, spent_usd=0.0))
            try:
                db.commit()
            except IntegrityError:
                db.rollback()
        reserved = db.execute(update(AIUsageMonth).where(
            AIUsageMonth.month == month,
            AIUsageMonth.spent_usd + AIUsageMonth.reserved_usd + reservation <= settings.ai_monthly_budget_usd,
        ).values(reserved_usd=AIUsageMonth.reserved_usd + reservation)).rowcount
        if not reserved:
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
    input_tokens = output_tokens = 0
    provider_invoked = False
    try:
        if mode == "openai":
            provider_invoked = True
            content, input_tokens, output_tokens = generate_openai(facts, payload.locale)
        else:
            content = mock_listing(profile.facts)
            input_tokens = output_tokens = 0
        content = sanitize_listing(content)
        findings = validate_listing(content, profile.facts)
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
        previous = db.scalar(select(func.max(StoreListingVersion.version_number)).where(StoreListingVersion.draft_id == draft.id)) or 0
        version = StoreListingVersion(
            draft_id=draft.id, job_id=job.id, version_number=previous + 1,
            locale=payload.locale, content=content.model_dump(), application_id=application.id,
            source_commit_sha=profile.source_commit_sha, analysis_report_id=profile.analysis_report_id,
            confirmed_facts_snapshot=json.loads(json.dumps(profile.facts)), provider=mode, model=model,
            prompt_version=PROMPT_VERSION, content_sha256=_listing_hash(content.model_dump()),
        )
        db.add(version)
        db.flush()
        for finding in findings:
            db.add(ListingValidationFinding(version_id=version.id, **finding))
        db.add(StoreListingLocalization(version_id=version.id, locale=payload.locale,
                                        content=content.model_dump(), status="draft"))
        usage_reported = mode == "openai" and (input_tokens > 0 or output_tokens > 0)
        cost = (estimate_generation_cost(input_tokens, output_tokens, model) if usage_reported else reservation) if mode == "openai" else 0.0
        if cost > settings.ai_max_generation_cost_usd:
            raise RuntimeError("Actual generation cost exceeded configured per-generation limit")
        job.status, job.input_tokens, job.output_tokens = "completed", input_tokens, output_tokens
        job.cost_usd, job.cost_is_estimate, job.completed_at = cost, mode == "openai", datetime.now(UTC)
        job.usage_reported = usage_reported
        job.reservation_usd = 0.0
        job.reservation_owner = None
        job.reservation_expires_at = None
        if mode == "openai":
            db.execute(update(AIUsageMonth).where(AIUsageMonth.month == month).values(
                reserved_usd=case((AIUsageMonth.reserved_usd < reservation, 0.0), else_=AIUsageMonth.reserved_usd - reservation),
                spent_usd=AIUsageMonth.spent_usd + cost,
            ))
        db.add(AIUsageRecord(job_id=job.id, month=month, model=model, input_tokens=input_tokens,
                             output_tokens=output_tokens, cost_usd=cost, mode=mode,
                             cost_is_estimate=mode == "openai"))
        db.commit()
        db.refresh(version)
        persisted_findings = list(db.scalars(select(ListingValidationFinding).where(ListingValidationFinding.version_id == version.id)))
        return {"job": _generation_job_json(job),
                "draft_id": draft.id, "version": _listing_version_json(version, persisted_findings)}
    except Exception as exc:
        db.rollback()
        failed = db.get(AIGenerationJob, job.id)
        if failed:
            failed.status = "failed"
            failed.error = "Generation failed; check AI configuration and retry."
            failed.completed_at = datetime.now(UTC)
            failed.input_tokens, failed.output_tokens = input_tokens, output_tokens
            failed.cost_usd = (
                estimate_generation_cost(input_tokens, output_tokens, model)
                if input_tokens or output_tokens
                else reservation if provider_invoked else 0.0
            )
            failed.cost_is_estimate = provider_invoked
            failed.usage_reported = provider_invoked and bool(input_tokens or output_tokens)
            failed.reservation_usd = 0.0
            failed.reservation_owner = None
            failed.reservation_expires_at = None
            db.add(AIUsageRecord(job_id=job.id, month=month, model=model,
                                 input_tokens=input_tokens, output_tokens=output_tokens,
                                 cost_usd=failed.cost_usd, mode=mode,
                                 cost_is_estimate=failed.cost_is_estimate))
            if mode == "openai" and reservation:
                db.execute(update(AIUsageMonth).where(AIUsageMonth.month == month).values(
                    reserved_usd=case(
                        (AIUsageMonth.reserved_usd < reservation, 0.0),
                        else_=AIUsageMonth.reserved_usd - reservation,
                    ),
                    spent_usd=AIUsageMonth.spent_usd + failed.cost_usd,
                ))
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
    content = sanitize_listing(ListingContent.model_validate(payload.model_dump()))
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
    latest = db.scalar(select(func.max(StoreListingVersion.version_number)).where(StoreListingVersion.draft_id == draft.id)) or 0
    version = StoreListingVersion(
        draft_id=draft.id, job_id=None, version_number=latest + 1, locale=source.locale,
        content=content.model_dump(), application_id=source.application_id,
        source_commit_sha=source.source_commit_sha, analysis_report_id=source.analysis_report_id,
        confirmed_facts_snapshot=json.loads(json.dumps(source.confirmed_facts_snapshot)),
        provider=source.provider, model=source.model, prompt_version=source.prompt_version,
        content_sha256=_listing_hash(content.model_dump()),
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
            "content_sha256": version.content_sha256,
            "version": _listing_version_json(version, list(db.scalars(select(ListingValidationFinding).where(ListingValidationFinding.version_id == version.id)))),
            "published": False}
