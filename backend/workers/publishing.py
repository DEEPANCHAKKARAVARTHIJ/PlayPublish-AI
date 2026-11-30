from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from sqlalchemy import and_, or_, select, update
from sqlalchemy.orm import sessionmaker

from backend.database.models import (
    ExternalOperationAttempt,
    GooglePlayConnection,
    PublishingJob,
    ReleaseManifest,
)
from backend.google_play import GooglePlayError
from backend.publishing import LIVE_MUTATIONS, execute_publishing_operation

LEASE_SECONDS = 45


def _heartbeat(factory: sessionmaker, job_id: str, worker_id: str) -> threading.Event:
    stopped = threading.Event()

    def run() -> None:
        while not stopped.wait(10):
            now = datetime.now(UTC)
            with factory() as db:
                row = db.get(PublishingJob, job_id)
                if not row or row.worker_id != worker_id or row.state != "running":
                    return
                if row.deadline_at and row.deadline_at <= now:
                    row.cancel_requested = True
                row.heartbeat_at, row.lease_expires_at = now, now + timedelta(seconds=LEASE_SECONDS)
                db.commit()

    threading.Thread(target=run, name=f"publishing-heartbeat-{job_id[:8]}", daemon=True).start()
    return stopped


def process_queued_job(factory: sessionmaker, worker_id: str | None = None) -> bool:
    worker_id = worker_id or str(uuid4())
    now = datetime.now(UTC)
    with factory() as db:
        row = db.scalar(select(PublishingJob).where(or_(
            PublishingJob.state == "queued",
            and_(PublishingJob.state == "running", or_(PublishingJob.lease_expires_at.is_(None), PublishingJob.lease_expires_at < now)),
        )).order_by(PublishingJob.created_at).limit(1))
        if not row:
            return False
        if row.state == "running" and row.mode == "live" and row.operation in LIVE_MUTATIONS:
            row.state, row.error_code, row.progress = "unknown", "worker_restart_outcome_unknown", "Prior external mutation outcome is unknown; reconcile before retrying"
            row.worker_id, row.lease_expires_at = None, None
            for attempt in db.scalars(select(ExternalOperationAttempt).where(ExternalOperationAttempt.job_id == row.id)):
                attempt.state, attempt.error_code = "unknown", row.error_code
            db.commit()
            return True
        if row.deadline_at and row.deadline_at <= now:
            row.state, row.error_code, row.progress = "failed", "deadline_exceeded", "Publishing operation exceeded its execution deadline"
            row.worker_id, row.lease_expires_at = None, None
            db.commit()
            return True
        job_id = row.id
        changed = db.execute(update(PublishingJob).where(PublishingJob.id == job_id,
            or_(PublishingJob.state == "queued", and_(PublishingJob.state == "running",
                or_(PublishingJob.lease_expires_at.is_(None), PublishingJob.lease_expires_at < now))))
            .values(state="running", worker_id=worker_id, heartbeat_at=now,
                lease_expires_at=now + timedelta(seconds=LEASE_SECONDS),
                progress="Publishing operation is running", updated_at=now))
        if changed.rowcount != 1:
            db.rollback()
            return False
        db.commit()

    beat = _heartbeat(factory, job_id, worker_id)
    try:
        with factory() as db:
            job = db.get(PublishingJob, job_id)
            manifest = db.get(ReleaseManifest, job.manifest_id) if job else None
            if not job or not manifest or job.worker_id != worker_id:
                return True
            execute_publishing_operation(db, job, manifest)
            job.worker_id, job.heartbeat_at, job.lease_expires_at = None, datetime.now(UTC), None
            job.updated_at = datetime.now(UTC)
            db.commit()
    except GooglePlayError as exc:
        with factory() as db:
            job = db.get(PublishingJob, job_id)
            if job and job.worker_id == worker_id:
                job.state = "unknown" if exc.outcome_unknown else "failed"
                job.error_code = exc.code
                job.progress = "External outcome is unknown; reconcile before retry" if exc.outcome_unknown else "Publishing operation failed; no automatic retry was attempted"
                if job.operation == "create_edit" and not exc.outcome_unknown:
                    connection = db.scalar(select(GooglePlayConnection).where(
                        GooglePlayConnection.application_id == job.application_id))
                    if connection and connection.active_edit_job_id == job.id:
                        connection.active_edit_job_id = None
                job.worker_id, job.lease_expires_at = None, None
                for attempt in db.scalars(select(ExternalOperationAttempt).where(ExternalOperationAttempt.job_id == job.id)):
                    attempt.state, attempt.error_code = job.state, exc.code
                db.commit()
    except Exception:  # noqa: BLE001 - persist a sanitized failure when an adapter or database boundary fails
        with factory() as db:
            job = db.get(PublishingJob, job_id)
            if job and job.worker_id == worker_id:
                unknown = job.mode == "live" and job.operation in LIVE_MUTATIONS
                job.state, job.error_code = ("unknown", "internal_operation_outcome_unknown") if unknown else ("failed", "internal_operation_error")
                job.progress = "Publishing operation failed; sensitive upstream detail was withheld"
                if job.operation == "create_edit" and not unknown:
                    connection = db.scalar(select(GooglePlayConnection).where(
                        GooglePlayConnection.application_id == job.application_id))
                    if connection and connection.active_edit_job_id == job.id:
                        connection.active_edit_job_id = None
                job.worker_id, job.lease_expires_at = None, None
                for attempt in db.scalars(select(ExternalOperationAttempt).where(ExternalOperationAttempt.job_id == job.id)):
                    attempt.state, attempt.error_code = "failed", job.error_code
                db.commit()
    finally:
        beat.set()
    return True


class PublishingWorker:
    def __init__(self, factory: sessionmaker):
        self.factory = factory
        self.worker_id = str(uuid4())
        self.stopped = threading.Event()
        self.thread: threading.Thread | None = None

    def start(self) -> None:
        with self.factory() as db:
            expired = list(db.scalars(select(PublishingJob).where(PublishingJob.state == "running",
                or_(PublishingJob.lease_expires_at.is_(None), PublishingJob.lease_expires_at < datetime.now(UTC)))))
            for row in expired:
                if row.mode == "live" and row.operation in LIVE_MUTATIONS:
                    row.state, row.error_code = "unknown", "worker_restart_outcome_unknown"
                    row.progress = "A live mutation may have reached Google Play; reconcile before any retry"
                else:
                    row.state, row.error_code = "queued", None
                    row.progress = "Recovered safely after server restart"
                row.worker_id, row.lease_expires_at = None, None
            db.commit()
        self.thread = threading.Thread(target=self._run, name="playpublish-google-play", daemon=True)
        self.thread.start()

    def _run(self) -> None:
        while not self.stopped.is_set():
            if not process_queued_job(self.factory, self.worker_id):
                self.stopped.wait(0.5)

    def stop(self) -> None:
        self.stopped.set()
        if self.thread:
            self.thread.join(timeout=2)
