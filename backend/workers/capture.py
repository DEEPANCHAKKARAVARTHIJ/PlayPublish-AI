from __future__ import annotations

import logging
import threading
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from sqlalchemy import or_, select, update
from sqlalchemy.orm import sessionmaker

from backend.database.models import BuildArtifact, BuildJob, CaptureDeviceLease, CaptureJob

LEASE_SECONDS = 240
logger = logging.getLogger(__name__)


def _heartbeat(factory: sessionmaker, job_id: str, worker_id: str) -> threading.Event:
    """Extends the capture and device leases while this worker still owns the job."""
    stopped = threading.Event()

    def run() -> None:
        while not stopped.wait(20):
            now = datetime.now(UTC)
            try:
                with factory() as db:
                    renewed = db.execute(
                        update(CaptureJob)
                        .where(
                            CaptureJob.id == job_id,
                            CaptureJob.worker_id == worker_id,
                            CaptureJob.status == "running",
                        )
                        .values(lease_expires_at=now + timedelta(seconds=LEASE_SECONDS))
                    )
                    if renewed.rowcount != 1:
                        db.rollback()
                        return
                    db.execute(
                        update(CaptureDeviceLease)
                        .where(CaptureDeviceLease.capture_job_id == job_id)
                        .values(lease_expires_at=now + timedelta(seconds=LEASE_SECONDS))
                    )
                    db.commit()
            except Exception:
                logger.warning("Capture heartbeat failed; retrying", exc_info=True)

    threading.Thread(target=run, name=f"capture-heartbeat-{job_id[:8]}", daemon=True).start()
    return stopped


def process_queued_capture(factory: sessionmaker, worker_id: str | None = None) -> bool:
    worker_id = worker_id or str(uuid4())
    now = datetime.now(UTC)
    with factory() as db:
        stale = list(db.scalars(select(CaptureJob).where(CaptureJob.status == "running",
            CaptureJob.lease_expires_at.is_not(None), CaptureJob.lease_expires_at < now)))
        for expired in stale:
            expired.status, expired.worker_id = "failed", None
            expired.error_code, expired.lease_expires_at = "capture_worker_lease_expired", None
            lease = db.scalar(select(CaptureDeviceLease).where(CaptureDeviceLease.capture_job_id == expired.id))
            if lease:
                db.delete(lease)
        if stale:
            db.commit()
        row = db.scalar(select(CaptureJob).where(CaptureJob.status == "queued").order_by(CaptureJob.created_at).limit(1))
        if row is None:
            return False
        deadline = row.deadline_at
        if deadline is not None and deadline.tzinfo is None:
            deadline = deadline.replace(tzinfo=UTC)  # SQLite returns naive UTC values
        if deadline and deadline <= now:
            row.status, row.error_code = "failed", "capture_deadline_exceeded"
            db.commit()
            return True
        lease = db.scalar(select(CaptureDeviceLease).where(CaptureDeviceLease.device_serial == row.device_serial))
        if lease is None or lease.capture_job_id != row.id:
            row.status, row.error_code = "failed", "capture_device_lease_missing"
            db.commit()
            return True
        lease.lease_expires_at = now + timedelta(seconds=LEASE_SECONDS)
        changed = db.execute(update(CaptureJob).where(CaptureJob.id == row.id, CaptureJob.status == "queued")
            .values(status="running", worker_id=worker_id, lease_expires_at=now + timedelta(seconds=LEASE_SECONDS)))
        if changed.rowcount != 1:
            db.rollback()
            return False
        job_id, application_id = row.id, row.application_id
        db.commit()
        artifact = db.scalar(select(BuildArtifact).join(BuildJob, BuildArtifact.job_id == BuildJob.id).where(
            BuildJob.application_id == application_id, BuildArtifact.sha256 == row.artifact_sha256))
        if artifact is None:
            row.status, row.error_code = "failed", "capture_artifact_missing"
            db.commit()
            db.execute(update(CaptureDeviceLease).where(CaptureDeviceLease.capture_job_id == job_id).values(lease_expires_at=now))
            db.commit()
            return True
        payload = {"scenario_id": row.scenario_id, "artifact_id": artifact.id, "device_serial": row.device_serial,
                   "confirm_physical_device": bool(row.device_profile.get("physical_device_confirmed")),
                   "_capture_job_id": job_id, "_capture_worker_id": worker_id}
    heartbeat = _heartbeat(factory, job_id, worker_id)
    try:
        from backend.api.routes import CAPTURE_WORKER_TOKEN, run_screenshot_capture

        payload["_internal_token"] = CAPTURE_WORKER_TOKEN
        with factory() as db:
            run_screenshot_capture(application_id, payload, db=db, _="capture-worker")
    except Exception:  # noqa: BLE001 - failure details from ADB and subprocess are not exposed
        with factory() as db:
            job = db.get(CaptureJob, job_id)
            if job and job.status == "running":
                job.status, job.error_code, job.worker_id = "failed", "capture_worker_error", None
                job.lease_expires_at = None
                lease = db.scalar(select(CaptureDeviceLease).where(CaptureDeviceLease.capture_job_id == job_id))
                if lease:
                    db.delete(lease)
                db.commit()
    finally:
        heartbeat.set()
    return True


class CaptureWorker:
    def __init__(self, factory: sessionmaker):
        self.factory = factory
        self.worker_id = str(uuid4())
        self.stopped = threading.Event()
        self.thread: threading.Thread | None = None

    def start(self) -> None:
        now = datetime.now(UTC)
        with self.factory() as db:
            stale = list(db.scalars(select(CaptureJob).where(CaptureJob.status == "running",
                or_(CaptureJob.lease_expires_at.is_(None), CaptureJob.lease_expires_at < now))))
            for job in stale:
                job.status, job.worker_id, job.error_code = "failed", None, "capture_worker_restart_requires_review"
                job.lease_expires_at = None
            db.commit()
            db.execute(update(CaptureDeviceLease).where(CaptureDeviceLease.lease_expires_at < now)
                .values(lease_expires_at=now))
            db.commit()
        self.thread = threading.Thread(target=self._run, name="playpublish-capture-worker", daemon=True)
        self.thread.start()

    def _run(self) -> None:
        while not self.stopped.is_set():
            try:
                if not process_queued_capture(self.factory, self.worker_id):
                    self.stopped.wait(0.5)
            except Exception:  # noqa: BLE001 - a transient database error must not kill the worker
                self.stopped.wait(1)

    def stop(self) -> None:
        self.stopped.set()
        if self.thread:
            self.thread.join(timeout=2)
