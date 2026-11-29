from __future__ import annotations

import threading
from datetime import UTC, datetime

from sqlalchemy import select, update
from sqlalchemy.orm import sessionmaker

from backend.analyzer.android import acquire_static_files, analyze_android
from backend.database.models import AnalysisJob, AnalysisReport, RepositoryConnection
from backend.integrations.github import GitHubClient, GitHubError, configured_client
from backend.settings import settings


def process_queued_job(factory: sessionmaker, github: GitHubClient | None = None) -> bool:
    github = github or configured_client()
    with factory() as db:
        job = db.scalar(
            select(AnalysisJob)
            .where(AnalysisJob.status == "queued")
            .order_by(AnalysisJob.created_at)
            .limit(1)
        )
        if not job:
            return False
        changed = db.execute(
            update(AnalysisJob)
            .where(AnalysisJob.id == job.id, AnalysisJob.status == "queued")
            .values(
                status="running",
                progress="Fetching bounded repository configuration",
                attempt_count=AnalysisJob.attempt_count + 1,
                updated_at=datetime.now(UTC),
            )
        )
        if changed.rowcount != 1:
            db.rollback()
            return False
        job_id = job.id
        db.commit()
    with factory() as db:
        job = db.get(AnalysisJob, job_id)
        connection = db.get(RepositoryConnection, job.repository_connection_id)
        try:
            if connection.repository_size_kb > settings.max_repository_size_mb * 1024:
                raise GitHubError(413, "Repository exceeds the configured size limit")
            contents = acquire_static_files(
                github, connection.owner, connection.repository, job.commit_sha
            )
            report = analyze_android(contents)
            record = AnalysisReport(
                job_id=job.id,
                application_id=job.application_id,
                commit_sha=job.commit_sha,
                summary=report,
            )
            db.add(record)
            db.flush()
            for finding in report.get("findings", []):
                from backend.database.models import EvidenceRecord

                db.add(EvidenceRecord(report_id=record.id, **finding))
            for dependency in report.get("dependencies", []):
                from backend.database.models import DetectedDependency

                db.add(
                    DetectedDependency(
                        report_id=record.id,
                        **dependency,
                    )
                )
            for permission in report.get("permissions", []):
                from backend.database.models import DetectedPermission

                db.add(DetectedPermission(report_id=record.id, **permission))
            for finding in report.get("compliance", []):
                from backend.database.models import ComplianceFinding

                db.add(ComplianceFinding(report_id=record.id, **finding))
            job.status = "completed"
            job.progress = "Analysis complete"
            job.error = None
        except Exception as exc:  # noqa: BLE001
            db.rollback()
            job = db.get(AnalysisJob, job_id)
            job.status = "failed"
            job.progress = "Analysis failed"
            job.error = (
                str(exc)[:500]
                if isinstance(exc, GitHubError)
                else "Analysis could not complete; retry after checking repository access and limits."
            )
        job.updated_at = datetime.now(UTC)
        db.commit()
    return True


class AnalysisWorker:
    def __init__(self, factory: sessionmaker):
        self.factory = factory
        self.stopped = threading.Event()
        self.thread: threading.Thread | None = None

    def start(self) -> None:
        with self.factory() as db:
            db.execute(
                update(AnalysisJob)
                .where(AnalysisJob.status == "running")
                .values(status="queued", progress="Recovered after server restart")
            )
            db.commit()
        self.thread = threading.Thread(target=self._run, name="playpublish-analysis", daemon=True)
        self.thread.start()

    def _run(self) -> None:
        while not self.stopped.is_set():
            if not process_queued_job(self.factory):
                self.stopped.wait(0.5)

    def stop(self) -> None:
        self.stopped.set()
        if self.thread:
            self.thread.join(timeout=2)
