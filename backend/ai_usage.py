"""Shared atomic AI budget reservations, settlement, idempotency and recovery."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import case, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.database.models import AIGenerationJob, AIUsageMonth, AIUsageRecord


def reserve_monthly_budget(db: Session, month: str, amount: float, budget: float) -> bool:
    if amount <= 0:
        return True
    if db.get(AIUsageMonth, month) is None:
        db.add(AIUsageMonth(month=month, reserved_usd=0.0, spent_usd=0.0))
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
    return bool(db.execute(update(AIUsageMonth).where(
        AIUsageMonth.month == month,
        AIUsageMonth.spent_usd + AIUsageMonth.reserved_usd + amount <= budget,
    ).values(reserved_usd=AIUsageMonth.reserved_usd + amount)).rowcount)


def settle_monthly_budget(db: Session, month: str, reserved: float, spent: float) -> None:
    if reserved <= 0 and spent <= 0:
        return
    db.execute(update(AIUsageMonth).where(AIUsageMonth.month == month).values(
        reserved_usd=case((AIUsageMonth.reserved_usd < reserved, 0.0),
                          else_=AIUsageMonth.reserved_usd - reserved),
        spent_usd=AIUsageMonth.spent_usd + spent,
    ))


def record_usage(db: Session, job: AIGenerationJob, month: str, input_tokens: int,
                 output_tokens: int, cost: float, *, estimated: bool) -> None:
    db.add(AIUsageRecord(job_id=job.id, month=month, model=job.model,
        input_tokens=input_tokens, output_tokens=output_tokens, cost_usd=cost,
        mode=job.mode, cost_is_estimate=estimated))


def idempotent_job(db: Session, key: str, request_fingerprint: str) -> AIGenerationJob | None:
    job = db.scalar(select(AIGenerationJob).where(AIGenerationJob.idempotency_key == key))
    if job is not None and job.request_fingerprint != request_fingerprint:
        raise ValueError("Idempotency key was already used for a different request")
    return job


def recover_expired_reservations(db: Session) -> int:
    """Charge outstanding reservations conservatively after their owner lease expires."""
    now = datetime.now(UTC)
    jobs = list(db.scalars(select(AIGenerationJob).where(
        AIGenerationJob.status == "running",
        AIGenerationJob.reservation_expires_at.is_not(None),
        AIGenerationJob.reservation_expires_at < now,
    )))
    recovered = 0
    for job in jobs:
        amount = job.reservation_usd
        changed = db.execute(update(AIGenerationJob).where(
            AIGenerationJob.id == job.id, AIGenerationJob.status == "running",
            AIGenerationJob.reservation_expires_at < now,
            AIGenerationJob.reservation_owner == job.reservation_owner,
        ).values(status="failed", error="Generation lease expired; estimated reserved cost was retained.",
            completed_at=now, cost_usd=amount, cost_is_estimate=True, usage_reported=False,
            reservation_usd=0.0, reservation_owner=None, reservation_expires_at=None)
            .execution_options(synchronize_session=False)).rowcount
        if changed != 1:
            continue
        if amount and job.reservation_month:
            settle_monthly_budget(db, job.reservation_month, amount, amount)
            record_usage(db, job, job.reservation_month, 0, 0, amount, estimated=True)
        recovered += 1
    if recovered:
        db.commit()
    return recovered
