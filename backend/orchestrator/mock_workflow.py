from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from backend.database.models import (
    Application,
    Approval,
    WorkflowEvent,
    WorkflowRun,
    WorkflowStatus,
    WorkflowStep,
)

PREPARATION_STEPS = ("analyze_project", "build_bundle", "validate_compliance", "prepare_release")


def _event(db: Session, run: WorkflowRun, event_type: str, message: str) -> None:
    db.add(WorkflowEvent(workflow_id=run.id, event_type=event_type, message=message))


def start_mock_workflow(
    db: Session, application: Application, idempotency_key: str, mode: str
) -> WorkflowRun:
    existing = db.scalar(
        select(WorkflowRun).where(
            WorkflowRun.application_id == application.id,
            WorkflowRun.idempotency_key == idempotency_key,
        )
    )
    if existing:
        return db.scalar(
            select(WorkflowRun)
            .where(WorkflowRun.id == existing.id)
            .options(selectinload(WorkflowRun.steps), selectinload(WorkflowRun.approvals))
        )

    run = WorkflowRun(
        application_id=application.id,
        kind="mock_publish_preparation",
        mode=mode,
        status=WorkflowStatus.RUNNING,
        idempotency_key=idempotency_key,
        attempt_count=1,
    )
    db.add(run)
    db.flush()
    for name in PREPARATION_STEPS:
        db.add(
            WorkflowStep(
                workflow_id=run.id,
                name=name,
                status="succeeded",
                output={
                    "mock": True,
                    "note": "No repository, build, or Play Console operation was performed.",
                },
                completed_at=datetime.now(UTC),
            )
        )
    run.current_step = "human_approval"
    run.status = WorkflowStatus.WAITING_APPROVAL
    db.add(
        Approval(
            workflow_id=run.id,
            kind="submit_for_review",
            summary="Review the prepared release before any submission or production action.",
        )
    )
    _event(db, run, "checkpoint", "Mock preparation complete; awaiting human approval.")
    db.commit()
    return db.scalar(
        select(WorkflowRun)
        .where(WorkflowRun.id == run.id)
        .options(selectinload(WorkflowRun.steps), selectinload(WorkflowRun.approvals))
    )


def decide_approval(
    db: Session, run: WorkflowRun, approval: Approval, approved: bool, decided_by: str
) -> None:
    approval.status = "approved" if approved else "rejected"
    approval.decided_by = decided_by
    approval.decided_at = datetime.now(UTC)
    run.status = WorkflowStatus.SUCCEEDED if approved else WorkflowStatus.FAILED
    run.current_step = None
    _event(db, run, "approval_decision", f"Approval {approval.status} by {decided_by}.")
    db.commit()
