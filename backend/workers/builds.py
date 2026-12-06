from __future__ import annotations

import logging
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from sqlalchemy import and_, or_, select, update
from sqlalchemy.orm import sessionmaker

from backend.builds.engine import BuildEngineError, run_isolated_build, stop_orphaned_builds
from backend.builds.environment import detect_environment
from backend.builds.source import BuildSourceError, acquire_repository
from backend.database.models import (
    AnalysisReport,
    Application,
    BuildArtifact,
    BuildJob,
    RepositoryConnection,
    SigningProfile,
)
from backend.integrations.github import GitHubClient, GitHubError, configured_client
from backend.settings import settings

# A build whose worker died this many times is failed, not reclaimed forever.
MAX_CLAIMS = 3
logger = logging.getLogger(__name__)
LEASE_SECONDS = 60
MAX_LOG_CHARS = 250_000


def _discard_generated(generated: list[dict], factory: sessionmaker) -> None:
    from backend.builds.artifacts import safe_path

    root = Path(settings.build_artifact_dir).expanduser()
    for artifact in generated:
        with factory() as db:
            referenced = db.scalar(
                select(BuildArtifact.id).where(
                    BuildArtifact.relative_path == artifact.get("path", "")
                )
            )
        if referenced:
            continue
        try:
            path = safe_path(root, artifact.get("path", ""))
        except (OSError, ValueError, RuntimeError):
            continue
        path.unlink(missing_ok=True)
        parent = path.parent
        while parent != root:
            try:
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent


def protected_artifacts(db) -> set[str]:
    """IDs and checksums of artifacts that release evidence still depends on.

    Retention never deletes an artifact referenced by a release manifest, a compliance
    report, a capture, a publishing or browser job, or a valid orchestration reference.
    """
    from backend.database.models import (
        CaptureJob,
        ComplianceReport,
        OrchestrationArtifactRef,
        ReleaseManifest,
    )

    protected: set[str] = set()
    protected.update(filter(None, db.scalars(select(ReleaseManifest.artifact_id))))
    protected.update(filter(None, db.scalars(select(ComplianceReport.build_artifact_sha256))))
    protected.update(filter(None, db.scalars(select(CaptureJob.artifact_sha256))))
    protected.update(
        filter(
            None,
            db.scalars(
                select(OrchestrationArtifactRef.ref_id).where(
                    OrchestrationArtifactRef.valid.is_(True)
                )
            ),
        )
    )
    return protected


def _expired(value: datetime | None, now: datetime) -> bool:
    if value is None:
        return False
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value <= now


def _heartbeat(factory: sessionmaker, job_id: str, worker_id: str) -> threading.Event:
    stop = threading.Event()

    def run() -> None:
        while not stop.wait(15):
            now = datetime.now(UTC)
            try:
                with factory() as db:
                    job = db.get(BuildJob, job_id)
                    if not job or job.worker_id != worker_id or job.status != "running":
                        return
                    if _expired(job.deadline_at, now):
                        job.cancel_requested = True
                    job.heartbeat_at = now
                    job.lease_expires_at = now + timedelta(seconds=LEASE_SECONDS)
                    db.commit()
            except Exception:
                logger.warning("Build heartbeat failed; retrying", exc_info=True)

    threading.Thread(target=run, name=f"build-heartbeat-{job_id[:8]}", daemon=True).start()
    return stop


def _claim(factory: sessionmaker, worker_id: str) -> str | None:
    now = datetime.now(UTC)
    with factory() as db:
        job = db.scalar(
            select(BuildJob)
            .where(
                or_(
                    BuildJob.status == "queued",
                    and_(
                        BuildJob.status == "running",
                        or_(BuildJob.lease_expires_at.is_(None), BuildJob.lease_expires_at < now),
                    ),
                )
            )
            .order_by(BuildJob.created_at)
            .limit(1)
        )
        if not job:
            return None
        job_id = job.id
        reclaim = job.status == "running"
        if _expired(job.deadline_at, now) or (reclaim and job.attempt_count >= MAX_CLAIMS):
            job.status = "failed"
            job.error_category = "timeout" if _expired(job.deadline_at, now) else "worker_lost"
            job.error = (
                "Build exceeded its execution deadline."
                if _expired(job.deadline_at, now)
                else "Build worker stopped repeatedly; the build was not retried again."
            )
            job.progress = "Build stopped"
            job.worker_id = None
            job.lease_expires_at = None
            db.commit()
            stop_orphaned_builds(job_id)
            return "handled"
        # A reclaimed build keeps its original deadline; restarts never extend it.
        deadline = (
            job.deadline_at
            if reclaim and job.deadline_at
            else now + timedelta(seconds=settings.build_timeout_seconds)
        )
        claimed = db.execute(
            update(BuildJob)
            .where(
                BuildJob.id == job.id,
                or_(
                    BuildJob.status == "queued",
                    and_(
                        BuildJob.status == "running",
                        or_(BuildJob.lease_expires_at.is_(None), BuildJob.lease_expires_at < now),
                    ),
                ),
            )
            .values(
                status="running",
                progress="Acquiring exact repository commit",
                attempt_count=BuildJob.attempt_count + 1,
                worker_id=worker_id,
                heartbeat_at=now,
                lease_expires_at=now + timedelta(seconds=LEASE_SECONDS),
                deadline_at=deadline,
                error=None,
                error_category=None,
                updated_at=now,
            )
            # SQLite returns naive datetimes; never evaluate the WHERE clause in Python.
            .execution_options(synchronize_session=False)
        )
        if claimed.rowcount != 1:
            db.rollback()
            return None
        db.commit()
        return job_id


def _safe_project_files(root: Path) -> dict[str, str]:
    files: dict[str, str] = {}
    for pattern in (
        "settings.gradle",
        "settings.gradle.kts",
        "build.gradle",
        "build.gradle.kts",
        "gradle/libs.versions.toml",
        "gradle/wrapper/gradle-wrapper.properties",
    ):
        for path in root.rglob(pattern.split("/")[-1]):
            if path.is_symlink() or not path.is_file():
                continue
            try:
                relative = path.relative_to(root).as_posix()
                if ".git" in path.parts or len(path.parts) > len(root.parts) + 5:
                    continue
                path.resolve().relative_to(root.resolve())
                if path.stat().st_size > 1024 * 1024:
                    continue
                files[relative] = path.read_text(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                continue
    return files


def process_queued_build(
    factory: sessionmaker,
    github: GitHubClient | None = None,
    worker_id: str | None = None,
    stop_event: threading.Event | None = None,
) -> bool:
    worker_id = worker_id or str(uuid4())
    github = github or configured_client()
    job_id = _claim(factory, worker_id)
    if not job_id:
        return False
    if job_id == "handled":
        return True
    heartbeat_stop = _heartbeat(factory, job_id, worker_id)
    temporary = None
    generated: list[dict] = []
    try:
        stop_orphaned_builds(job_id)
        with factory() as db:
            job = db.get(BuildJob, job_id)
            if not job or job.worker_id != worker_id or job.status != "running":
                return True
            connection = db.get(RepositoryConnection, job.repository_connection_id)
            analysis = db.scalar(
                select(AnalysisReport)
                .where(
                    AnalysisReport.application_id == job.application_id,
                    AnalysisReport.commit_sha == job.commit_sha,
                )
                .order_by(AnalysisReport.created_at.desc())
            )
            if job.cancel_requested:
                job.status = "cancelled"
                job.progress = "Cancelled before source acquisition"
                job.worker_id = None
                job.lease_expires_at = None
                db.commit()
                return True
            if connection.repository_size_kb > settings.max_build_repository_mb * 1024:
                raise BuildEngineError(
                    "resource_limit", "Repository exceeds configured build size limit."
                )
            owner, repository, commit_sha = connection.owner, connection.repository, job.commit_sha
            captured = {
                "id": job.id,
                "application_id": job.application_id,
                "module_path": job.module_path,
                "variant": job.variant,
                "artifact_type": job.build_type,
                "sign_release": job.sign_release,
                "commit_sha": job.commit_sha,
                "signing_profile": None,
                "expected_metadata": {
                    key: (analysis.summary.get(key) or {}).get("value") if analysis else None
                    for key in ("application_id", "version_code", "version_name")
                },
            }
            if job.signing_profile_id:
                profile = db.get(SigningProfile, job.signing_profile_id)
                if not profile or profile.application_id != job.application_id:
                    raise BuildEngineError("signing", "Selected signing profile is unavailable.")
                application = db.get(Application, job.application_id)
                captured["signing_profile"] = {
                    "application_id": profile.application_id,
                    "package_name": application.package_name if application else None,
                    "keystore_path": profile.keystore_path,
                    "keystore_root": str(Path(settings.signing_profile_dir).expanduser()),
                    "key_alias": profile.key_alias,
                    "store_password_env": profile.store_password_env,
                    "key_password_env": profile.key_password_env,
                    "certificate_sha256": profile.certificate_sha256,
                    "expected_upload_certificate_sha256": profile.expected_upload_certificate_sha256,
                    "test_only": profile.test_only,
                    "production_approved_at": profile.production_approved_at,
                }

        def should_stop() -> str | None:
            if stop_event and stop_event.is_set():
                return "cancelled"
            with factory() as db:
                job = db.get(BuildJob, job_id)
                if not job or job.worker_id != worker_id or job.status != "running":
                    return "cancelled"
                if job.cancel_requested:
                    return "cancelled"
                if _expired(job.deadline_at, datetime.now(UTC)):
                    return "timeout"
            return None

        temporary = acquire_repository(owner, repository, commit_sha, github.token, should_stop)
        root = Path(temporary.name).resolve()
        project_files = _safe_project_files(root)
        environment = detect_environment(project_files)
        with factory() as db:
            job = db.get(BuildJob, job_id)
            if job and job.worker_id == worker_id:
                job.environment = environment
                job.progress = "Environment detected; starting isolated Gradle build"
                db.commit()

        last_persist = 0.0

        def on_line(line: str) -> None:
            nonlocal last_persist
            now = datetime.now(UTC)
            with factory() as db:
                job = db.get(BuildJob, job_id)
                if not job or job.worker_id != worker_id or job.status != "running":
                    return
                job.log = (job.log + line + "\n")[-MAX_LOG_CHARS:]
                job.heartbeat_at = now
                if now.timestamp() - last_persist >= 0.5:
                    job.progress = line[:255] or "Gradle build in progress"
                    last_persist = now.timestamp()
                db.commit()

        generated = run_isolated_build(
            workspace=root,
            application_id=captured["application_id"],
            job_id=captured["id"],
            commit_sha=captured["commit_sha"],
            module_path=captured["module_path"],
            variant=captured["variant"],
            artifact_type=captured["artifact_type"],
            expected_metadata=captured["expected_metadata"],
            sign_release=captured["sign_release"],
            signing_profile=captured["signing_profile"],
            on_line=on_line,
            should_stop=should_stop,
        )
        with factory() as db:
            job = db.get(BuildJob, job_id)
            if not job or job.worker_id != worker_id or job.status != "running":
                _discard_generated(generated, factory)
                return True
            if job.cancel_requested:
                _discard_generated(generated, factory)
                job.status = "cancelled"
                job.progress = "Build cancelled"
            else:
                for artifact in generated:
                    db.add(
                        BuildArtifact(
                            job_id=job.id,
                            artifact_type=artifact["artifact_type"],
                            relative_path=artifact["path"],
                            sha256=artifact["sha256"],
                            size_bytes=artifact["size_bytes"],
                            signed=artifact["signed"],
                            validation=artifact["validation"],
                        )
                    )
                job.status = "completed"
                job.progress = "Build complete; Android artifact validated"
                job.error = None
                job.error_category = None
            job.worker_id = None
            job.lease_expires_at = None
            job.heartbeat_at = datetime.now(UTC)
            job.updated_at = datetime.now(UTC)
            db.commit()
    except (BuildEngineError, BuildSourceError, GitHubError) as exc:
        _discard_generated(generated, factory)
        with factory() as db:
            job = db.get(BuildJob, job_id)
            if job and job.worker_id == worker_id and job.status == "running":
                category = getattr(exc, "category", "repository_access")
                job.status = "cancelled" if category == "cancelled" else "failed"
                job.error_category = category
                job.error = str(exc)[:1000]
                job.progress = "Build cancelled" if job.status == "cancelled" else "Build failed"
                job.worker_id = None
                job.lease_expires_at = None
                job.updated_at = datetime.now(UTC)
                db.commit()
    except Exception:  # noqa: BLE001
        _discard_generated(generated, factory)
        with factory() as db:
            job = db.get(BuildJob, job_id)
            if job and job.worker_id == worker_id and job.status == "running":
                job.status = "failed"
                job.error_category = "internal_error"
                job.error = (
                    "Build could not complete; check environment configuration and redacted logs."
                )
                job.progress = "Build failed"
                job.worker_id = None
                job.lease_expires_at = None
                job.updated_at = datetime.now(UTC)
                db.commit()
    finally:
        heartbeat_stop.set()
        if temporary is not None:
            temporary.cleanup()
    return True


class BuildWorker:
    def __init__(self, factory: sessionmaker):
        self.factory = factory
        self.stopped = threading.Event()
        self.worker_id = str(uuid4())
        self.thread: threading.Thread | None = None

    def start(self) -> None:
        with self.factory() as db:
            db.execute(
                update(BuildJob)
                .where(BuildJob.status == "running", BuildJob.lease_expires_at.is_(None))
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
        try:
            self._cleanup_artifacts()
        except Exception:
            logger.exception("Artifact retention cleanup failed; artifacts were kept")
        self.thread = threading.Thread(target=self._run, name="playpublish-build", daemon=True)
        self.thread.start()

    def _run(self) -> None:
        while not self.stopped.is_set():
            try:
                if not process_queued_build(
                    self.factory, worker_id=self.worker_id, stop_event=self.stopped
                ):
                    self.stopped.wait(0.5)
            except Exception:
                logger.exception("Build worker iteration failed; continuing")
                self.stopped.wait(2)

    def _cleanup_artifacts(self) -> None:
        from backend.builds.artifacts import cleanup_orphaned_files, safe_path

        root = Path(settings.build_artifact_dir).expanduser()
        if root.is_symlink():
            return
        with self.factory() as db:
            rows = list(db.scalars(select(BuildArtifact)))
            cutoff = datetime.now(UTC) - timedelta(days=settings.artifact_retention_days)
            protected = protected_artifacts(db)
            referenced: set[str] = set()
            expired: list[str] = []
            for artifact in rows:
                created = artifact.created_at
                if created.tzinfo is None:
                    created = created.replace(tzinfo=UTC)
                if created < cutoff and not (
                    artifact.id in protected or artifact.sha256 in protected
                ):
                    expired.append(artifact.relative_path)
                    db.delete(artifact)
                else:
                    referenced.add(artifact.relative_path)
            # Rows are removed first; files are unlinked only after the commit succeeds.
            db.commit()
        for relative_path in expired:
            try:
                path = safe_path(root, relative_path)
            except (OSError, ValueError, RuntimeError):
                continue
            if path.is_file():
                path.unlink(missing_ok=True)
        cleanup_orphaned_files(
            root,
            referenced,
            older_than_seconds=settings.artifact_retention_days * 86400,
        )

    def stop(self) -> None:
        self.stopped.set()
        active: list[str] = []
        with self.factory() as db:
            active = list(
                db.scalars(
                    select(BuildJob.id).where(
                        BuildJob.status == "running", BuildJob.worker_id == self.worker_id
                    )
                )
            )
            db.execute(
                update(BuildJob)
                .where(BuildJob.status == "running", BuildJob.worker_id == self.worker_id)
                .values(cancel_requested=True, progress="Worker shutting down")
            )
            db.commit()
        for job_id in active:
            stop_orphaned_builds(job_id)
        if self.thread:
            self.thread.join(timeout=20)
