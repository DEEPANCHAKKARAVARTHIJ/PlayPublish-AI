"""Phase 11 Task 8: worker claims, fencing and bounded reclaims (SQLite and PostgreSQL)."""

from __future__ import annotations

import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from backend.database.models import AnalysisJob, AnalysisReport, Application, RepositoryConnection
from backend.main import create_app
from backend.workers import analysis


def _app(url: str):
    return create_app(
        database_url=url,
        auth_username="developer",
        auth_password="test-only-password",
        auth_secret="test-only-secret-that-is-long-enough-0001",
        start_analysis_worker=False,
    )


def _queued_job(factory, **overrides) -> str:
    with factory() as db:
        application = Application(name=f"Worker {uuid4().hex[:6]}", repository_url="https://github.com/x/w")
        db.add(application)
        db.flush()
        repo = RepositoryConnection(
            application_id=application.id, owner="x", repository="w", visibility="public",
            default_branch="main", repository_size_kb=1,
        )
        db.add(repo)
        db.flush()
        job = AnalysisJob(
            application_id=application.id, repository_connection_id=repo.id, branch="main",
            commit_sha=uuid4().hex[:40].ljust(40, "0"), attempt_index=1, status="queued", **overrides,
        )
        db.add(job)
        db.commit()
        return job.id


@pytest.fixture(params=["sqlite", "postgres"])
def factory(request, tmp_path, monkeypatch):
    if request.param == "postgres":
        if not os.getenv("TEST_POSTGRES_URL"):
            pytest.skip("CI PostgreSQL service only")
        url = os.environ["TEST_POSTGRES_URL"]
    else:
        url = f"sqlite:///{(tmp_path / 'workers.db').as_posix()}"
    app = _app(url)
    monkeypatch.setattr(analysis, "acquire_static_files", lambda *args: {})
    with TestClient(app):
        yield app.state.session_factory


def _reports(factory, job_id) -> int:
    with factory() as db:
        return db.scalar(select(func.count()).select_from(AnalysisReport).where(AnalysisReport.job_id == job_id))


def test_concurrent_workers_claim_a_job_exactly_once(factory, monkeypatch):
    job_id = _queued_job(factory)
    gate = threading.Barrier(6)

    def slow_analysis(_contents):
        time.sleep(0.2)
        return {"summary": {}}

    monkeypatch.setattr(analysis, "analyze_android", slow_analysis)

    def worker(index):
        gate.wait()
        return analysis.process_queued_job(factory, github=object(), worker_id=f"worker-{index}")

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(worker, range(6)))
    assert _reports(factory, job_id) == 1
    with factory() as db:
        job = db.get(AnalysisJob, job_id)
        assert job.status == "completed" and job.attempt_count == 1


def test_stale_worker_result_is_discarded_after_losing_its_lease(factory, monkeypatch):
    job_id = _queued_job(factory)

    def lose_lease(_contents):
        # Another worker reclaimed the job while this one was still analysing.
        with factory() as db:
            job = db.get(AnalysisJob, job_id)
            job.worker_id, job.status = "other-worker", "completed"
            db.commit()
        return {"summary": {}}

    monkeypatch.setattr(analysis, "analyze_android", lose_lease)
    analysis.process_queued_job(factory, github=object(), worker_id="stale-worker")
    assert _reports(factory, job_id) == 0
    with factory() as db:
        assert db.get(AnalysisJob, job_id).worker_id == "other-worker"


def test_stale_worker_failure_never_overwrites_the_current_owner(factory, monkeypatch):
    job_id = _queued_job(factory)

    def lose_then_crash(_contents):
        with factory() as db:
            job = db.get(AnalysisJob, job_id)
            job.worker_id = "other-worker"
            db.commit()
        raise RuntimeError("worker crashed")

    monkeypatch.setattr(analysis, "analyze_android", lose_then_crash)
    analysis.process_queued_job(factory, github=object(), worker_id="stale-worker")
    with factory() as db:
        job = db.get(AnalysisJob, job_id)
        assert job.status == "running" and job.worker_id == "other-worker"


def test_repeatedly_abandoned_jobs_are_failed_not_reclaimed_forever(factory):
    expired = datetime.now(UTC) - timedelta(minutes=5)
    job_id = _queued_job(factory)
    with factory() as db:
        job = db.get(AnalysisJob, job_id)
        job.status, job.attempt_count, job.lease_expires_at = "running", analysis.MAX_CLAIMS, expired
        job.deadline_at = datetime.now(UTC) + timedelta(hours=1)
        db.commit()
    assert analysis.process_queued_job(factory, github=object(), worker_id="w") is True
    with factory() as db:
        job = db.get(AnalysisJob, job_id)
        assert job.status == "failed" and "repeatedly" in job.error


def test_reclaimed_job_keeps_its_original_deadline(factory, monkeypatch):
    original = datetime.now(UTC) + timedelta(minutes=3)
    job_id = _queued_job(factory)
    with factory() as db:
        job = db.get(AnalysisJob, job_id)
        job.status, job.attempt_count = "running", 1
        job.lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
        job.deadline_at = original
        db.commit()
    seen = {}

    def capture_deadline(_contents):
        with factory() as db:
            deadline = db.get(AnalysisJob, job_id).deadline_at
            seen["deadline"] = deadline if deadline.tzinfo else deadline.replace(tzinfo=UTC)
        return {"summary": {}}

    monkeypatch.setattr(analysis, "analyze_android", capture_deadline)
    analysis.process_queued_job(factory, github=object(), worker_id="w")
    assert abs((seen["deadline"] - original).total_seconds()) < 1


def test_worker_loop_survives_transient_errors(monkeypatch, tmp_path):
    calls = []

    def flaky(*_args, **_kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("database is locked")
        return False

    monkeypatch.setattr(analysis, "process_queued_job", flaky)
    worker = analysis.AnalysisWorker(factory=None)
    thread = threading.Thread(target=worker._run, daemon=True)
    thread.start()
    deadline = time.time() + 5
    while len(calls) < 2 and time.time() < deadline:
        time.sleep(0.05)
    worker.stopped.set()
    thread.join(timeout=5)
    assert len(calls) >= 2 and not thread.is_alive()
