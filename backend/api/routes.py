from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import FileResponse
from sqlalchemy import func, select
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
    WorkflowRead,
    WorkflowStart,
)
from backend.builds.environment import detect_environment
from backend.database.db import get_db
from backend.database.models import (
    AnalysisJob,
    AnalysisReport,
    Application,
    Approval,
    BuildArtifact,
    BuildJob,
    RepositoryConnection,
    WorkflowRun,
)
from backend.integrations.github import GitHubError, configured_client, token_is_configured
from backend.orchestrator.mock_workflow import decide_approval, start_mock_workflow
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
        raise HTTPException(status_code=422, detail="Only a Release variant can use the release signer")
    if payload.sign_release and not settings.signing_is_configured:
        raise HTTPException(
            status_code=409,
            detail="Release signing is not configured in backend secret settings",
        )
    branch = payload.branch or connection.default_branch
    try:
        github = configured_client()
        if payload.commit_sha:
            commits = github.commits(connection.owner, connection.repository, branch)
            if not any(item["commit_sha"] == payload.commit_sha for item in commits):
                raise HTTPException(
                    status_code=422, detail="Selected commit is not in the selected branch's recent history"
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
        raise HTTPException(status_code=422, detail="Selected module is not a verified Android application module")
    if module.get("variants") and normalized_variant not in module["variants"]:
        raise HTTPException(status_code=422, detail="Selected build variant was not found in this application module")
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
        select(BuildJob).where(
            BuildJob.application_id == application_id, BuildJob.id == job_id
        )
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
        select(BuildJob).where(
            BuildJob.application_id == application_id, BuildJob.id == job_id
        )
    )
    if job is None:
        raise HTTPException(status_code=404, detail="Build job not found")
    if job.status == "queued":
        job.status, job.progress = "cancelled", "Cancelled before execution"
    elif job.status == "running":
        job.cancel_requested = True
        job.progress = "Cancellation requested"
    else:
        raise HTTPException(status_code=409, detail="Only active build jobs can be cancelled")
    db.commit()
    db.refresh(job)
    return _build_json(job, db)


@router.post("/applications/{application_id}/builds/{job_id}/retry", status_code=status.HTTP_202_ACCEPTED)
def retry_build(
    application_id: str,
    job_id: str,
    db: Session = Depends(get_db),
    _: str = Depends(current_user),
) -> dict:
    previous = db.scalar(
        select(BuildJob).where(
            BuildJob.application_id == application_id, BuildJob.id == job_id
        )
    )
    if previous is None:
        raise HTTPException(status_code=404, detail="Build job not found")
    if previous.status not in ("failed", "cancelled"):
        raise HTTPException(status_code=409, detail="Only failed or cancelled builds can be retried")
    attempts = db.scalar(
        select(func.count())
        .select_from(BuildJob)
        .where(
            BuildJob.application_id == previous.application_id,
            BuildJob.commit_sha == previous.commit_sha,
            BuildJob.module_path == previous.module_path,
            BuildJob.variant == previous.variant,
            BuildJob.build_type == previous.build_type,
        )
    ) or 0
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
        select(BuildJob).where(
            BuildJob.application_id == application_id, BuildJob.id == job_id
        )
    )
    artifact = db.scalar(
        select(BuildArtifact).where(
            BuildArtifact.job_id == job_id, BuildArtifact.id == artifact_id
        )
    )
    if job is None or artifact is None:
        raise HTTPException(status_code=404, detail="Build artifact not found")
    base = Path(settings.build_artifact_dir).expanduser().resolve()
    artifact_path = (base / artifact.relative_path).resolve()
    try:
        artifact_path.relative_to(base)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="Build artifact not found") from exc
    if not artifact_path.is_file() or artifact_path.is_symlink():
        raise HTTPException(status_code=404, detail="Build artifact is unavailable")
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
