from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from backend.api.auth import current_user
from backend.api.schemas import (
    ApplicationCreate,
    ApplicationRead,
    ApprovalDecision,
    WorkflowRead,
    WorkflowStart,
)
from backend.database.db import get_db
from backend.database.models import Application, Approval, WorkflowRun
from backend.orchestrator.mock_workflow import decide_approval, start_mock_workflow

router = APIRouter()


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
            return existing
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
