from __future__ import annotations

import logging
import threading
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from sqlalchemy import and_, or_, select, update
from sqlalchemy.orm import sessionmaker

from backend.database.models import (
    ExternalOperationAttempt,
    GooglePlayConnection,
    PlayEditSession,
    PublishingJob,
    ReleaseManifest,
)
from backend.google_play import GooglePlayError
from backend.publishing import (
    LIVE_MUTATIONS,
    _release_package_lock,
    execute_publishing_operation,
    request_was_sent,
)

LEASE_SECONDS = 45


def _block_edit_after_unknown(db, job: PublishingJob) -> None:
    """An uncertain mutation invalidates the edit's validation and blocks the package
    until a developer reconciles it; nothing may build on top of it."""
    edit_id = (job.operation_payload or {}).get("edit_session_id")
    edit = db.get(PlayEditSession, edit_id) if edit_id else None
    if edit is None:
        edit = db.scalar(select(PlayEditSession).where(PlayEditSession.job_id == job.id))
    if edit is not None:
        edit.state = "blocked"
        if hasattr(edit, "validated_fingerprint"):
            edit.validated_fingerprint = None
        _release_package_lock(db, edit.job_id, blocked=True)
    else:
        _release_package_lock(db, job.id, blocked=True)
logger = logging.getLogger(__name__)


def _utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _heartbeat(
    factory: sessionmaker, job_id: str, worker_id: str, generation: int
) -> threading.Event:
    stopped = threading.Event()

    def run() -> None:
        while not stopped.wait(10):
            now = datetime.now(UTC)
            try:
                with factory() as db:
                    row = db.get(PublishingJob, job_id)
                    if (
                        not row
                        or row.worker_id != worker_id
                        or row.lease_generation != generation
                        or row.state != "running"
                    ):
                        return
                    if _utc(row.deadline_at) and _utc(row.deadline_at) <= now:
                        row.cancel_requested = True
                    row.heartbeat_at = now
                    row.lease_expires_at = now + timedelta(seconds=LEASE_SECONDS)
                    db.commit()
            except Exception:
                logger.warning("Publishing heartbeat failed; retrying", exc_info=True)

    threading.Thread(target=run, name=f"publishing-heartbeat-{job_id[:8]}", daemon=True).start()
    return stopped


def process_queued_job(factory: sessionmaker, worker_id: str | None = None) -> bool:
    worker_id = worker_id or str(uuid4())
    now = datetime.now(UTC)
    with factory() as db:
        row = db.scalar(
            select(PublishingJob)
            .where(
                or_(
                    PublishingJob.state == "queued",
                    and_(
                        PublishingJob.state == "running",
                        or_(
                            PublishingJob.lease_expires_at.is_(None),
                            PublishingJob.lease_expires_at < now,
                        ),
                    ),
                )
            )
            .order_by(PublishingJob.created_at)
            .limit(1)
        )
        if not row:
            return False
        if row.state == "running" and row.mode == "live" and row.operation in LIVE_MUTATIONS:
            # Fenced reclaim: only if the lease is still expired at this generation (a
            # heartbeat that just renewed it wins).
            fenced = db.execute(
                update(PublishingJob)
                .where(
                    PublishingJob.id == row.id,
                    PublishingJob.state == "running",
                    PublishingJob.lease_generation == row.lease_generation,
                    or_(
                        PublishingJob.lease_expires_at.is_(None),
                        PublishingJob.lease_expires_at < now,
                    ),
                )
                .values(lease_expires_at=now)
                .execution_options(synchronize_session=False)
            )
            if fenced.rowcount != 1:
                db.rollback()
                return False
            row.state, row.error_code, row.progress = (
                "unknown",
                "worker_restart_outcome_unknown",
                "Prior external mutation outcome is unknown; reconcile before retrying",
            )
            row.worker_id, row.lease_expires_at = None, None
            row.lease_generation += 1
            for attempt in db.scalars(
                select(ExternalOperationAttempt).where(ExternalOperationAttempt.job_id == row.id)
            ):
                attempt.state, attempt.error_code = "unknown", row.error_code
            edit_id = (row.operation_payload or {}).get("edit_session_id")
            if edit_id:
                db.execute(
                    update(PlayEditSession)
                    .where(
                        PlayEditSession.id == edit_id,
                        PlayEditSession.active_operation_job_id == row.id,
                    )
                    .values(active_operation_job_id=None)
                )
            db.commit()
            return True
        if _utc(row.deadline_at) and _utc(row.deadline_at) <= now:
            row.state, row.error_code, row.progress = (
                "failed",
                "deadline_exceeded",
                "Publishing operation exceeded its execution deadline",
            )
            row.worker_id, row.lease_expires_at = None, None
            edit_id = (row.operation_payload or {}).get("edit_session_id")
            if edit_id:
                db.execute(
                    update(PlayEditSession)
                    .where(
                        PlayEditSession.id == edit_id,
                        PlayEditSession.active_operation_job_id == row.id,
                    )
                    .values(active_operation_job_id=None)
                )
            if row.operation == "create_edit":
                connection = db.scalar(
                    select(GooglePlayConnection).where(
                        GooglePlayConnection.application_id == row.application_id
                    )
                )
                if connection and connection.active_edit_job_id == row.id:
                    connection.active_edit_job_id = None
                _release_package_lock(db, row.id)
            db.commit()
            return True
        job_id = row.id
        changed = db.execute(
            update(PublishingJob)
            .where(
                PublishingJob.id == job_id,
                or_(
                    PublishingJob.state == "queued",
                    and_(
                        PublishingJob.state == "running",
                        or_(
                            PublishingJob.lease_expires_at.is_(None),
                            PublishingJob.lease_expires_at < now,
                        ),
                    ),
                ),
            )
            .values(
                state="running",
                worker_id=worker_id,
                heartbeat_at=now,
                lease_expires_at=now + timedelta(seconds=LEASE_SECONDS),
                lease_generation=PublishingJob.lease_generation + 1,
                progress="Publishing operation is running",
                updated_at=now,
            )
            # SQLite returns naive datetimes; never evaluate the WHERE clause in Python.
            .execution_options(synchronize_session=False)
        )
        if changed.rowcount != 1:
            db.rollback()
            return False
        db.commit()
        # Reload: the claim UPDATE bypassed the identity map.
        claimed = db.get(PublishingJob, job_id, populate_existing=True)
        generation = claimed.lease_generation

    beat = _heartbeat(factory, job_id, worker_id, generation)
    try:
        with factory() as db:
            job = db.get(PublishingJob, job_id)
            manifest = db.get(ReleaseManifest, job.manifest_id) if job else None
            if (
                not job
                or not manifest
                or job.worker_id != worker_id
                or job.lease_generation != generation
                or job.state != "running"
            ):
                return True
            execute_publishing_operation(db, job, manifest)
            completed = db.execute(
                update(PublishingJob)
                .where(
                    PublishingJob.id == job_id,
                    PublishingJob.worker_id == worker_id,
                    PublishingJob.lease_generation == generation,
                )
                .values(
                    worker_id=None,
                    heartbeat_at=datetime.now(UTC),
                    lease_expires_at=None,
                    updated_at=datetime.now(UTC),
                )
            )
            if completed.rowcount != 1:
                db.rollback()
                return True
            edit_id = (job.operation_payload or {}).get("edit_session_id")
            if edit_id:
                db.execute(
                    update(PlayEditSession)
                    .where(
                        PlayEditSession.id == edit_id,
                        PlayEditSession.active_operation_job_id == job_id,
                    )
                    .values(active_operation_job_id=None)
                )
            db.commit()
    except GooglePlayError as exc:
        with factory() as db:
            job = db.get(PublishingJob, job_id)
            if job and job.worker_id == worker_id and job.lease_generation == generation:
                job.state = "unknown" if exc.outcome_unknown else "failed"
                job.error_code = exc.code
                job.progress = (
                    "External outcome is unknown; reconcile before retry"
                    if exc.outcome_unknown
                    else "Publishing operation failed; no automatic retry was attempted"
                )
                if job.operation == "create_edit" and not exc.outcome_unknown:
                    connection = db.scalar(
                        select(GooglePlayConnection).where(
                            GooglePlayConnection.application_id == job.application_id
                        )
                    )
                    persisted_edit = db.scalar(
                        select(PlayEditSession).where(PlayEditSession.job_id == job.id)
                    )
                    if (
                        not persisted_edit
                        and connection
                        and connection.active_edit_job_id == job.id
                    ):
                        connection.active_edit_job_id = None
                    if not persisted_edit:
                        _release_package_lock(db, job.id)
                if job.state == "unknown":
                    _block_edit_after_unknown(db, job)
                job.worker_id, job.lease_expires_at = None, None
                for attempt in db.scalars(
                    select(ExternalOperationAttempt).where(
                        ExternalOperationAttempt.job_id == job.id
                    )
                ):
                    attempt.state, attempt.error_code = job.state, exc.code
                edit_id = (job.operation_payload or {}).get("edit_session_id")
                if edit_id:
                    db.execute(
                        update(PlayEditSession)
                        .where(
                            PlayEditSession.id == edit_id,
                            PlayEditSession.active_operation_job_id == job.id,
                        )
                        .values(active_operation_job_id=None)
                    )
                db.commit()
    except Exception:  # noqa: BLE001 - persist a sanitized failure when an adapter or database boundary fails
        with factory() as db:
            job = db.get(PublishingJob, job_id)
            if job and job.worker_id == worker_id and job.lease_generation == generation:
                # Unknown only if a request may actually have reached Google; failures of
                # checks that run before sending are definite.
                unknown = (
                    job.mode == "live"
                    and job.operation in LIVE_MUTATIONS
                    and request_was_sent(job.id)
                )
                job.state, job.error_code = (
                    ("unknown", "internal_operation_outcome_unknown")
                    if unknown
                    else ("failed", "internal_operation_error")
                )
                job.progress = "Publishing operation failed; sensitive upstream detail was withheld"
                if unknown:
                    _block_edit_after_unknown(db, job)
                if job.operation == "create_edit" and not unknown:
                    connection = db.scalar(
                        select(GooglePlayConnection).where(
                            GooglePlayConnection.application_id == job.application_id
                        )
                    )
                    persisted_edit = db.scalar(
                        select(PlayEditSession).where(PlayEditSession.job_id == job.id)
                    )
                    if (
                        not persisted_edit
                        and connection
                        and connection.active_edit_job_id == job.id
                    ):
                        connection.active_edit_job_id = None
                    if not persisted_edit:
                        _release_package_lock(db, job.id)
                job.worker_id, job.lease_expires_at = None, None
                for attempt in db.scalars(
                    select(ExternalOperationAttempt).where(
                        ExternalOperationAttempt.job_id == job.id
                    )
                ):
                    attempt.state, attempt.error_code = job.state, job.error_code
                edit_id = (job.operation_payload or {}).get("edit_session_id")
                if edit_id:
                    db.execute(
                        update(PlayEditSession)
                        .where(
                            PlayEditSession.id == edit_id,
                            PlayEditSession.active_operation_job_id == job.id,
                        )
                        .values(active_operation_job_id=None)
                    )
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
            expired = list(
                db.scalars(
                    select(PublishingJob).where(
                        PublishingJob.state == "running",
                        or_(
                            PublishingJob.lease_expires_at.is_(None),
                            PublishingJob.lease_expires_at < datetime.now(UTC),
                        ),
                    )
                )
            )
            for row in expired:
                if row.mode == "live" and row.operation in LIVE_MUTATIONS:
                    row.state, row.error_code = "unknown", "worker_restart_outcome_unknown"
                    row.progress = (
                        "A live mutation may have reached Google Play; reconcile before any retry"
                    )
                else:
                    row.state, row.error_code = "queued", None
                    row.progress = "Recovered safely after server restart"
                row.worker_id, row.lease_expires_at = None, None
                row.lease_generation += 1
                edit_id = (row.operation_payload or {}).get("edit_session_id")
                if edit_id:
                    db.execute(
                        update(PlayEditSession)
                        .where(
                            PlayEditSession.id == edit_id,
                            PlayEditSession.active_operation_job_id == row.id,
                        )
                        .values(active_operation_job_id=None)
                    )
            db.commit()
        self.thread = threading.Thread(
            target=self._run, name="playpublish-google-play", daemon=True
        )
        self.thread.start()

    def _run(self) -> None:
        while not self.stopped.is_set():
            try:
                if not process_queued_job(self.factory, self.worker_id):
                    self.stopped.wait(0.5)
            except Exception:  # noqa: BLE001 - a transient database error must not kill the worker
                self.stopped.wait(1)

    def stop(self) -> None:
        self.stopped.set()
        if self.thread:
            self.thread.join(timeout=2)
