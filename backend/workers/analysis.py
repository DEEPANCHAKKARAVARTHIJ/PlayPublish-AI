from __future__ import annotations

import logging
import threading
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from sqlalchemy import and_, or_, select, update
from sqlalchemy.orm import sessionmaker

from backend.analyzer.android import ANALYZER_VERSION, acquire_static_files, analyze_android
from backend.database.models import (
    AnalysisJob,
    AnalysisReport,
    ComplianceFinding,
    DetectedDependency,
    DetectedPermission,
    EvidenceRecord,
    RepositoryConnection,
)
from backend.integrations.github import GitHubClient, GitHubError, configured_client
from backend.settings import settings

LEASE_SECONDS = 60
# A job whose worker died this many times is failed instead of being reclaimed forever.
MAX_CLAIMS = 3
logger = logging.getLogger(__name__)


def _expired(value: datetime | None, now: datetime) -> bool:
    if value is None:
        return False
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value <= now


def persist_analysis_report(db, job: AnalysisJob, report: dict) -> AnalysisReport:
    """Store an analyzer result and its evidence rows for a claimed job (no commit)."""
    record = AnalysisReport(
        job_id=job.id,
        application_id=job.application_id,
        commit_sha=job.commit_sha,
        analyzer_version=job.analyzer_version or ANALYZER_VERSION,
        summary=report,
    )
    db.add(record)
    db.flush()
    from backend.database.models import Application
    from backend.package_identity import record_package_identity

    application = db.get(Application, job.application_id)
    if application is not None:
        record_package_identity(db, application, report)
    for finding in report.get("findings", []):
        db.add(EvidenceRecord(report_id=record.id, **finding))
    for dependency in report.get("dependencies", []):
        db.add(DetectedDependency(report_id=record.id, **dependency))
    for permission in report.get("permissions", []):
        db.add(DetectedPermission(report_id=record.id, **permission))
    for finding in report.get("compliance", []):
        db.add(ComplianceFinding(report_id=record.id, **finding))
    return record


def _start_heartbeat(factory: sessionmaker, job_id: str, worker_id: str) -> threading.Event:
    stop = threading.Event()

    def run() -> None:
        while not stop.wait(15):
            now = datetime.now(UTC)
            try:
                with factory() as db:
                    job = db.get(AnalysisJob, job_id)
                    if not job or job.worker_id != worker_id or job.status != "running":
                        return
                    if _expired(job.deadline_at, now):
                        job.cancel_requested = True
                    job.heartbeat_at = now
                    job.lease_expires_at = now + timedelta(seconds=LEASE_SECONDS)
                    db.commit()
            except Exception:
                logger.warning("Analysis heartbeat failed; retrying", exc_info=True)

    threading.Thread(target=run, name=f"analysis-heartbeat-{job_id[:8]}", daemon=True).start()
    return stop


def process_queued_job(
    factory: sessionmaker, github: GitHubClient | None = None, worker_id: str | None = None
) -> bool:
    github = github or configured_client()
    worker_id = worker_id or str(uuid4())
    now = datetime.now(UTC)
    with factory() as db:
        job = db.scalar(
            select(AnalysisJob)
            .where(
                or_(
                    AnalysisJob.status == "queued",
                    and_(
                        AnalysisJob.status == "running",
                        or_(AnalysisJob.lease_expires_at.is_(None), AnalysisJob.lease_expires_at < now),
                    ),
                )
            )
            .order_by(AnalysisJob.created_at)
            .limit(1)
        )
        if not job:
            return False
        job_id = job.id
        reclaim = job.status == "running"
        if _expired(job.deadline_at, now) or (reclaim and job.attempt_count >= MAX_CLAIMS):
            job.status = "failed"
            job.error = (
                "Analysis exceeded its execution deadline."
                if _expired(job.deadline_at, now)
                else "Analysis worker stopped repeatedly; the job was not retried again."
            )
            job.progress = "Analysis stopped"
            job.worker_id = None
            job.lease_expires_at = None
            db.commit()
            return True
        # A reclaimed job keeps its original deadline; restarts never extend it.
        deadline = (
            job.deadline_at
            if reclaim and job.deadline_at
            else now + timedelta(seconds=settings.analysis_timeout_seconds)
        )
        changed = db.execute(
            update(AnalysisJob)
            .where(
                AnalysisJob.id == job.id,
                or_(
                    AnalysisJob.status == "queued",
                    and_(
                        AnalysisJob.status == "running",
                        or_(AnalysisJob.lease_expires_at.is_(None), AnalysisJob.lease_expires_at < now),
                    ),
                ),
            )
            .values(
                status="running",
                progress="Fetching bounded repository configuration",
                attempt_count=AnalysisJob.attempt_count + 1,
                worker_id=worker_id,
                heartbeat_at=now,
                lease_expires_at=now + timedelta(seconds=LEASE_SECONDS),
                deadline_at=deadline,
                updated_at=now,
            )
            # SQLite returns naive datetimes; never evaluate the WHERE clause in Python.
            .execution_options(synchronize_session=False)
        )
        if changed.rowcount != 1:
            db.rollback()
            return False
        db.commit()

    heartbeat_stop = _start_heartbeat(factory, job_id, worker_id)
    try:
        with factory() as db:
            job = db.get(AnalysisJob, job_id)
            connection = db.get(RepositoryConnection, job.repository_connection_id)
            if job.cancel_requested:
                job.status = "cancelled"
                job.progress = "Cancelled before source acquisition"
                job.worker_id = None
                job.lease_expires_at = None
                db.commit()
                return True
            if connection.repository_size_kb > settings.max_repository_size_mb * 1024:
                raise GitHubError(413, "Repository exceeds the configured size limit")
            contents = acquire_static_files(
                github, connection.owner, connection.repository, job.commit_sha
            )
            report = analyze_android(contents)
            db.refresh(job)
            if job.worker_id != worker_id or job.status != "running":
                # Lease lost to another worker: its result is authoritative, discard ours.
                db.rollback()
                return True
            if job.cancel_requested:
                job.status = "cancelled"
                job.progress = "Analysis cancelled"
            elif _expired(job.deadline_at, datetime.now(UTC)):
                job.status = "failed"
                job.error = "Analysis exceeded its execution deadline."
                job.progress = "Analysis deadline exceeded"
            else:
                persist_analysis_report(db, job, report)
                job.status = "completed"
                job.progress = "Analysis complete"
                job.error = None
            job.worker_id = None
            job.lease_expires_at = None
            job.updated_at = datetime.now(UTC)
            db.commit()
    except Exception as exc:  # noqa: BLE001
        with factory() as db:
            # Fenced: only the worker that still owns the running job may fail it.
            db.execute(
                update(AnalysisJob)
                .where(
                    AnalysisJob.id == job_id,
                    AnalysisJob.worker_id == worker_id,
                    AnalysisJob.status == "running",
                )
                .values(
                    status="failed",
                    progress="Analysis failed",
                    error=(
                        str(exc)[:500]
                        if isinstance(exc, GitHubError)
                        else "Analysis could not complete; retry after checking repository "
                        "access and limits."
                    ),
                    worker_id=None,
                    lease_expires_at=None,
                    updated_at=datetime.now(UTC),
                )
                .execution_options(synchronize_session=False)
            )
            db.commit()
    finally:
        heartbeat_stop.set()
    return True


class AnalysisWorker:
    def __init__(self, factory: sessionmaker):
        self.factory = factory
        self.stopped = threading.Event()
        self.worker_id = str(uuid4())
        self.thread: threading.Thread | None = None

    def start(self) -> None:
        # Phase 2 jobs predate worker leases; recover only legacy running rows without one.
        with self.factory() as db:
            db.execute(
                update(AnalysisJob)
                .where(AnalysisJob.status == "running", AnalysisJob.lease_expires_at.is_(None))
                .values(
                    status="queued",
                    progress="Recovered after server restart",
                    worker_id=None,
                    heartbeat_at=None,
                    deadline_at=None,
                    updated_at=datetime.now(UTC),
                )
            )
            db.commit()
        self.thread = threading.Thread(target=self._run, name="playpublish-analysis", daemon=True)
        self.thread.start()

    def _run(self) -> None:
        while not self.stopped.is_set():
            try:
                if not process_queued_job(self.factory, worker_id=self.worker_id):
                    self.stopped.wait(0.5)
            except Exception:
                logger.exception("Analysis worker iteration failed; continuing")
                self.stopped.wait(2)

    def stop(self) -> None:
        self.stopped.set()
        if self.thread:
            self.thread.join(timeout=2)
