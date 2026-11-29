import hashlib
import json
from datetime import UTC, datetime

from sqlalchemy import select, update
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
    fingerprint = hashlib.sha256(json.dumps({"mode": mode}, sort_keys=True).encode()).hexdigest()
    existing = db.scalar(
        select(WorkflowRun).where(
            WorkflowRun.application_id == application.id,
            WorkflowRun.idempotency_key == idempotency_key,
        )
    )
    if existing:
        if existing.request_fingerprint and existing.request_fingerprint != fingerprint:
            raise ValueError("Idempotency key was already used with a different payload")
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
        request_fingerprint=fingerprint,
        attempt_count=1,
    )
    db.add(run)
    db.flush()
    for order_index, name in enumerate(PREPARATION_STEPS):
        db.add(
            WorkflowStep(
                workflow_id=run.id,
                name=name,
                order_index=order_index,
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
) -> bool:
    decision = "approved" if approved else "rejected"
    workflow_status = WorkflowStatus.SUCCEEDED if approved else WorkflowStatus.FAILED
    timestamp = datetime.now(UTC)
    approval_result = db.execute(
        update(Approval)
        .where(
            Approval.id == approval.id,
            Approval.workflow_id == run.id,
            Approval.status == "pending",
        )
        .values(status=decision, decided_by=decided_by, decided_at=timestamp)
    )
    if approval_result.rowcount != 1:
        db.rollback()
        return False

    workflow_result = db.execute(
        update(WorkflowRun)
        .where(
            WorkflowRun.id == run.id,
            WorkflowRun.status == WorkflowStatus.WAITING_APPROVAL,
        )
        .values(status=workflow_status, current_step=None, updated_at=timestamp)
    )
    if workflow_result.rowcount != 1:
        db.rollback()
        return False

    db.add(
        WorkflowEvent(
            workflow_id=run.id,
            event_type="approval_decision",
            message=f"Approval {decision} by {decided_by}.",
        )
    )
    db.commit()
    return True
