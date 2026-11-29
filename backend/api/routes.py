from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from backend.api.auth import current_user
from backend.api.schemas import (
    AnalysisStart,
    ApplicationCreate,
    ApplicationRead,
    ApprovalDecision,
    WorkflowRead,
    WorkflowStart,
)
from backend.database.db import get_db
from backend.database.models import (
    AnalysisJob,
    AnalysisReport,
    Application,
    Approval,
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
        select(AnalysisReport).where(
            AnalysisReport.application_id == app.id, AnalysisReport.commit_sha == sha
        )
    )
    if prior:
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
    if attempts >= 3:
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
        "error": job.error,
        "report": report.summary if report else None,
    }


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
