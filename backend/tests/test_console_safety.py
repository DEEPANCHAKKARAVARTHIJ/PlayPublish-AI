"""Phase 9 Task 1 regression tests for Play Console browser safety and lease coordination."""

from __future__ import annotations

import os
import threading
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.console_agent import (
    BrowserGateError,
    ConsoleBrowserWorker,
    _capture_redacted,
    _email_hash,
    preflight_browser_action,
    route_decision,
    sensitive_page_reason,
)
from backend.database.db import Base
from backend.database.models import (
    Application,
    BrowserActionAttempt,
    BrowserApproval,
    BrowserJob,
    BrowserProfile,
    BrowserSession,
    ExternalOperationAttempt,
    GooglePlayConnection,
    GooglePlayPackageLock,
    PlayConsolePackageLease,
    PlayEditSession,
    PublishingJob,
    ReleaseManifest,
)
from backend.main import create_app
from backend.package_leases import (
    acquire_package_lease,
    release_blocked_lease_after_reconciliation,
    set_owned_lease_state,
)
from backend.settings import settings

PACKAGE = "com.example.game"
IDENTITY = _email_hash("fixture.developer@example.com")


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "console_browser_live_enabled", True)
    monkeypatch.setattr(settings, "console_browser_evidence_dir", str(tmp_path / "evidence"))
    app = create_app(
        database_url=f"sqlite:///{(tmp_path / 'safety.db').as_posix()}",
        auth_username="developer",
        auth_password="test-only-password",
        auth_secret="test-only-console-secret-long-enough-003",
        start_analysis_worker=False,
        start_console_browser_worker=False,
    )
    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/token", json={"username": "developer", "password": "test-only-password"}
        )
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        application = client.post(
            "/api/v1/applications",
            headers=headers,
            json={"name": "Test Game", "repository_url": "https://github.com/example/game"},
        ).json()
        factory = app.state.session_factory
        with factory() as db:
            db.get(Application, application["id"]).package_name = PACKAGE
            db.commit()
        yield SimpleNamespace(
            client=client,
            headers=headers,
            app_id=application["id"],
            factory=factory,
            root=f"/api/v1/applications/{application['id']}",
            tmp=tmp_path,
        )


def _live_job(db, app_id, *, actions, state="running", workflow="application_registration"):
    now = datetime.now(UTC)
    profile = BrowserProfile(
        application_id=app_id,
        name=f"p-{uuid4().hex[:6]}",
        profile_key=str(uuid4()),
        selected_account_label="fixture",
        account_identity_hash=IDENTITY,
        account_identity_source="independently_verified",
        created_by="developer",
    )
    db.add(profile)
    db.flush()
    session = BrowserSession(
        application_id=app_id,
        profile_id=profile.id,
        package_name=PACKAGE,
        execution_mode="live",
        account_identity_hash=IDENTITY,
        account_identity_source="independently_verified",
        state="active",
        deadline_at=now + timedelta(minutes=30),
        created_by="developer",
    )
    db.add(session)
    db.flush()
    job = BrowserJob(
        application_id=app_id,
        session_id=session.id,
        profile_id=profile.id,
        package_name=PACKAGE,
        workflow_type=workflow,
        execution_mode="live",
        account_identity_hash=IDENTITY,
        action_plan=actions,
        workflow_metadata={},
        plan_fingerprint=uuid4().hex + uuid4().hex,
        state=state,
        progress="Running",
        deadline_at=now + timedelta(minutes=10),
        lease_expires_at=now + timedelta(minutes=1),
        lease_generation=1,
        created_by="developer",
    )
    db.add(job)
    db.flush()
    db.add(
        BrowserApproval(
            job_id=job.id,
            plan_fingerprint=job.plan_fingerprint,
            package_name=PACKAGE,
            execution_mode="live",
            account_identity_hash=IDENTITY,
            approved_by="developer",
            developer_authorized=True,
            authorized_sequence=0,
            expires_at=now + timedelta(minutes=5),
        )
    )
    return session, job


# --- navigation and evidence policy ---------------------------------------------------


@pytest.mark.parametrize(
    ("url", "navigation", "main_frame", "expected"),
    [
        ("https://play.google.com/console/u/0/developers", True, True, "allow"),
        ("https://accounts.google.com/signin/v2/identifier", True, True, "allow"),
        ("https://evil.example/console", True, True, "top_level_navigation_blocked"),
        ("https://play.google.com/store/apps", True, True, "top_level_navigation_blocked"),
        ("http://play.google.com/console", True, True, "insecure_or_credentialed_url"),
        ("https://user:pw@play.google.com/console", True, True, "insecure_or_credentialed_url"),
        ("https://www.gstatic.com/console.js", False, False, "allow"),
        ("https://lh3.googleusercontent.com/a/avatar", False, False, "allow"),
        ("https://playconsole-pa.clients6.google.com/v1/x", False, False, "allow"),
        ("https://www.google.com/recaptcha/api2/anchor", True, False, "allow"),
        ("https://evil.example/pixel.png", False, False, "resource_host_not_allowlisted"),
        ("https://gstatic.com.evil.example/x.js", False, False, "resource_host_not_allowlisted"),
        ("data:image/png;base64,AAAA", False, False, "allow"),
    ],
)
def test_route_policy_restricts_navigation_and_allows_reviewed_google_resources(
    url, navigation, main_frame, expected
):
    assert route_decision(url, navigation=navigation, main_frame=main_frame) == expected


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        ("https://accounts.google.com/signin/v2/identifier", "authentication_or_non_console_page"),
        ("https://play.google.com/console/u/0/signin", "sensitive_path"),
        ("https://play.google.com/console/u/0/challenge/totp", "sensitive_path"),
        ("https://play.google.com/store/apps", "non_console_path"),
        ("https://play.google.com/console/u/0/developers/1/app-list", None),
    ],
)
def test_sensitive_pages_are_never_captured(url, reason):
    assert sensitive_page_reason(url) == reason


class _BrokenLocator:
    def __init__(self, fail: bool):
        self.fail = fail

    def all(self):
        if self.fail:
            raise RuntimeError("detached during masking")
        return []

    def count(self):
        return 0

    def inner_text(self, timeout=None):
        return "Console text with owner@example.com"


class _FakePage:
    url = "https://play.google.com/console/u/0/developers/1/app-list"

    def __init__(self, fail_masking: bool):
        self.fail_masking = fail_masking
        self.screenshots = 0

    def locator(self, selector):
        return _BrokenLocator(self.fail_masking and selector != "body")

    def get_by_text(self, _pattern):
        return _BrokenLocator(False)

    def title(self):
        return "Console"

    def screenshot(self, **_kwargs):
        self.screenshots += 1
        return b"not reached"


def test_screenshot_redaction_fails_closed_when_masking_cannot_complete(env):
    page = _FakePage(fail_masking=True)
    snapshot, file_name, digest = _capture_redacted(page, None, None)
    assert file_name is None and digest is None
    assert snapshot["screenshot_withheld_reason"] == "redaction_failed"
    assert page.screenshots == 0
    assert "owner@example.com" not in str(snapshot)
    assert not (env.tmp / "evidence").exists() or not any((env.tmp / "evidence").iterdir())


# --- lease coordination ---------------------------------------------------------------


def _race(factory, attempts: int) -> list[bool]:
    barrier = threading.Barrier(attempts)
    results: list[bool] = []
    lock = threading.Lock()

    def contender(index: int) -> None:
        kind = "browser" if index % 2 else "publishing"
        barrier.wait()
        with factory() as db:
            try:
                won = acquire_package_lease(db, PACKAGE, kind, f"owner-{index}", None)
                db.commit()
            except Exception:  # noqa: BLE001 - a lost race may surface as a DB conflict
                db.rollback()
                won = False
        with lock:
            results.append(won)

    threads = [threading.Thread(target=contender, args=(i,)) for i in range(attempts)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return results


def test_concurrent_api_and_browser_lease_acquisition_has_exactly_one_owner(env):
    results = _race(env.factory, 8)
    assert results.count(True) == 1
    with env.factory() as db:
        lease = db.get(PlayConsolePackageLease, PACKAGE)
        assert lease.state == "held"
        # Released leases can be re-raced and still produce a single winner.
        lease.state = "released"
        db.commit()
    assert _race(env.factory, 8).count(True) == 1


@pytest.mark.skipif(not os.getenv("TEST_POSTGRES_URL"), reason="PostgreSQL service required")
def test_postgres_concurrent_lease_acquisition_has_exactly_one_owner():
    engine = create_engine(os.environ["TEST_POSTGRES_URL"], pool_size=10)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    with factory() as db:
        db.query(PlayConsolePackageLease).filter_by(package_name=PACKAGE).delete()
        db.commit()
    try:
        assert _race(factory, 10).count(True) == 1
        with factory() as db:
            db.get(PlayConsolePackageLease, PACKAGE).state = "released"
            db.commit()
        assert _race(factory, 10).count(True) == 1
    finally:
        with factory() as db:
            db.query(PlayConsolePackageLease).filter_by(package_name=PACKAGE).delete()
            db.commit()
        engine.dispose()


def test_blocked_lease_is_only_released_by_reconciliation(env):
    with env.factory() as db:
        assert acquire_package_lease(db, PACKAGE, "browser", "job-1", None)
        assert set_owned_lease_state(db, PACKAGE, "browser", "job-1", "blocked")
        assert not set_owned_lease_state(db, PACKAGE, "browser", "job-1", "released")
        assert not acquire_package_lease(db, PACKAGE, "publishing", "job-2", None)
        assert not acquire_package_lease(db, PACKAGE, "browser", "job-1", None)
        assert release_blocked_lease_after_reconciliation(db, PACKAGE, "browser", "job-1")
        assert acquire_package_lease(db, PACKAGE, "publishing", "job-2", None)
        db.commit()


def test_browser_refuses_lease_while_api_edit_or_uncertain_api_lock_exists(env):
    with env.factory() as db:
        _session, job = _live_job(db, env.app_id, actions=[{"action": "fill_text"}])
        db.add(
            GooglePlayPackageLock(
                package_name=PACKAGE, credential_identity_hash="c" * 64, state="blocked"
            )
        )
        db.commit()
        assert ConsoleBrowserWorker._acquire_package_lease(db, job) is False
        db.query(GooglePlayPackageLock).delete()
        db.add(
            GooglePlayConnection(
                application_id=env.app_id, package_name=PACKAGE, active_edit_job_id="edit-job"
            )
        )
        db.commit()
        assert ConsoleBrowserWorker._acquire_package_lease(db, job) is False


# --- per-action rechecks ------------------------------------------------------------


def test_preflight_rechecks_every_live_gate_before_each_action(env, monkeypatch):
    with env.factory() as db:
        session, job = _live_job(db, env.app_id, actions=[{"action": "fill_text"}])
        assert acquire_package_lease(db, PACKAGE, "browser", job.id, IDENTITY)
        db.commit()
        preflight_browser_action(db, job, session)

        def expect(code):
            with pytest.raises(BrowserGateError, match=code):
                preflight_browser_action(db, job, session)

        monkeypatch.setattr(settings, "console_browser_live_enabled", False)
        expect("browser_live_mode_disabled")
        monkeypatch.setattr(settings, "console_browser_live_enabled", True)

        session.account_identity_source = "observed_mismatch"
        expect("account_identity_mismatch")
        session.account_identity_source = "independently_verified"

        session.account_identity_hash = "d" * 64
        expect("browser_account_changed")
        session.account_identity_hash = IDENTITY

        session.deadline_at = datetime.now(UTC) - timedelta(seconds=1)
        expect("browser_session_deadline_exceeded")
        session.deadline_at = datetime.now(UTC) + timedelta(minutes=5)

        job.authorization_sequence = 1  # an intervention happened after approval
        expect("browser_approval_expired")
        job.authorization_sequence = 0

        approval = db.query(BrowserApproval).filter_by(job_id=job.id).one()
        approval.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        expect("browser_approval_expired")
        approval.expires_at = datetime.now(UTC) + timedelta(minutes=5)

        set_owned_lease_state(db, PACKAGE, "browser", job.id, "blocked")
        expect("package_lease_not_held")


class _PageAfterMutation:
    url = "https://play.google.com/console/u/0/developers/4815162342/create-new-app"

    def get_by_text(self, *_args, **_kwargs):
        return self

    def wait_for(self, **_kwargs):
        raise TimeoutError("state never appeared")


def test_read_only_failure_after_completed_mutation_keeps_lease_blocked(env, monkeypatch):
    actions = [
        {"action": "fill_text", "label": "App name", "value": "Game", "evidence_path": "x"},
        {"action": "wait_for_state", "expected_text": "Saved", "timeout_ms": 100},
    ]
    with env.factory() as db:
        session, job = _live_job(db, env.app_id, actions=actions)
        assert acquire_package_lease(db, PACKAGE, "browser", job.id, IDENTITY)
        db.add(
            BrowserActionAttempt(
                job_id=job.id,
                action_index=0,
                action_type="fill_text",
                state="completed",
                summary="Filled",
            )
        )
        job.next_action_index = 1
        db.commit()
        job_id, session_id = job.id, session.id
    page = _PageAfterMutation()
    runtime = SimpleNamespace(handle=lambda _sid: (None, None, page))
    worker = ConsoleBrowserWorker(env.factory, runtime=runtime)
    worker._execute_plan(job_id, 1)
    with env.factory() as db:
        job = db.get(BrowserJob, job_id)
        lease = db.get(PlayConsolePackageLease, PACKAGE)
        assert job.state == "unknown"
        assert lease.state == "blocked"
        assert session_id


def test_paused_jobs_expire_and_release_only_when_no_mutation_ran(env):
    with env.factory() as db:
        _s, clean = _live_job(db, env.app_id, actions=[{"action": "fill_text"}], state="awaiting_reapproval")
        clean.deadline_at = datetime.now(UTC) - timedelta(seconds=1)
        assert acquire_package_lease(db, PACKAGE, "browser", clean.id, IDENTITY)
        db.commit()
        clean_id = clean.id
    worker = ConsoleBrowserWorker(env.factory, runtime=SimpleNamespace(handle=lambda _s: None))
    assert worker._recover_stale_jobs() is True
    with env.factory() as db:
        assert db.get(BrowserJob, clean_id).state == "failed"
        assert db.get(PlayConsolePackageLease, PACKAGE).state == "released"


# --- reauthorization and reconciliation via the API ---------------------------------


def test_intervention_requires_reapproval_and_reauth_reverification(env):
    root = env.root + "/play-console"
    with env.factory() as db:
        session, job = _live_job(
            db,
            env.app_id,
            actions=[{"action": "manual_intervention", "message": "Sign in"}],
            state="awaiting_manual_intervention",
        )
        from backend.database.models import ManualInterventionRequest

        intervention = ManualInterventionRequest(
            application_id=env.app_id,
            session_id=session.id,
            job_id=job.id,
            intervention_type="authentication",
            message="Sign in manually",
        )
        db.add(intervention)
        session.account_verified_at = datetime.now(UTC) - timedelta(minutes=5)
        db.commit()
        job_id, fingerprint, intervention_id = job.id, job.plan_fingerprint, intervention.id
    resolved = env.client.post(
        root + f"/jobs/{job_id}/interventions/{intervention_id}/resolve",
        headers=env.headers,
        json={"decision": "continue", "developer_confirmed": True},
    )
    assert resolved.status_code == 200, resolved.text
    assert resolved.json()["state"] == "awaiting_reapproval"
    assert resolved.json()["authorization_sequence"] == 1
    stale = env.client.post(
        root + f"/jobs/{job_id}/approve",
        headers=env.headers,
        json={"fingerprint": fingerprint, "developer_authorized": True},
    )
    assert stale.status_code == 409
    assert "Confirm the selected account again" in stale.json()["detail"]
    with env.factory() as db:
        db.get(BrowserSession, db.get(BrowserJob, job_id).session_id).account_verified_at = (
            datetime.now(UTC)
        )
        db.commit()
    fresh = env.client.post(
        root + f"/jobs/{job_id}/approve",
        headers=env.headers,
        json={"fingerprint": fingerprint, "developer_authorized": True},
    )
    assert fresh.status_code == 200, fresh.text
    with env.factory() as db:
        approval = db.query(BrowserApproval).filter_by(job_id=job_id).one()
        assert approval.authorized_sequence == 1


def test_registration_workflow_can_be_reconciled_with_plan_fingerprint(env):
    root = env.root + "/play-console"
    with env.factory() as db:
        _session, job = _live_job(db, env.app_id, actions=[{"action": "fill_text"}], state="unknown")
        assert acquire_package_lease(db, PACKAGE, "browser", job.id, IDENTITY)
        set_owned_lease_state(db, PACKAGE, "browser", job.id, "blocked")
        db.commit()
        job_id, plan = job.id, job.plan_fingerprint
    payload = {
        "package_name": PACKAGE,
        "plan_fingerprint": plan,
        "observed_status": "no_change_confirmed",
        "evidence_note": "Reviewed the Create app form; nothing was saved or submitted.",
        "confirm_package_lock_release": True,
        "developer_confirmed": True,
    }
    wrong = env.client.post(
        root + f"/jobs/{job_id}/reconcile",
        headers=env.headers,
        json={**payload, "plan_fingerprint": "0" * 64},
    )
    assert wrong.status_code == 409
    done = env.client.post(root + f"/jobs/{job_id}/reconcile", headers=env.headers, json=payload)
    assert done.status_code == 200, done.text
    assert done.json()["lock_released"] is True
    with env.factory() as db:
        assert db.get(PlayConsolePackageLease, PACKAGE).state == "released"


def test_dry_run_reapproval_updates_single_approval_row(env):
    root = env.root + "/play-console"
    profile = env.client.post(
        root + "/profiles", headers=env.headers, json={"name": "dry", "selected_account_label": "x"}
    ).json()
    session = env.client.post(
        root + "/sessions",
        headers=env.headers,
        json={
            "profile_id": profile["id"],
            "package_name": PACKAGE,
            "mode": "dry_run",
            "authorize_visible_browser": True,
        },
    ).json()
    preview = env.client.post(
        root + "/jobs/preview",
        headers=env.headers,
        json={
            "session_id": session["id"],
            "workflow_type": "testing_assistance",
            "mode": "dry_run",
            "actions": [{"action": "inspect_page"}],
        },
    ).json()
    body = {"fingerprint": preview["plan_fingerprint"], "developer_authorized": True}
    first = env.client.post(root + f"/jobs/{preview['id']}/approve", headers=env.headers, json=body)
    second = env.client.post(root + f"/jobs/{preview['id']}/approve", headers=env.headers, json=body)
    assert first.status_code == 200 and second.status_code == 200
    with env.factory() as db:
        assert db.query(BrowserApproval).filter_by(job_id=preview["id"]).count() == 1


# --- Publishing API reconciliation keeps lock ownership straight ---------------------


def _publishing_edit(db, app_id):
    manifest = ReleaseManifest(
        application_id=app_id,
        artifact_id=str(uuid4()),
        analysis_report_id=str(uuid4()),
        listing_version_id=str(uuid4()),
        compliance_report_id=str(uuid4()),
        commit_sha="a" * 40,
        package_name=PACKAGE,
        version_code=2,
        version_name="1.0",
        artifact_sha256="b" * 64,
        certificate_sha256="c" * 64,
        track="internal",
        intended_status="draft",
        execution_mode="live",
        manifest={},
        fingerprint="e" * 64,
    )
    db.add(manifest)
    db.flush()
    create_job = PublishingJob(
        application_id=app_id,
        manifest_id=manifest.id,
        mode="live",
        idempotency_key="create",
        operation="create_edit",
        state="completed",
    )
    db.add(create_job)
    db.flush()
    edit = PlayEditSession(
        application_id=app_id,
        job_id=create_job.id,
        package_name=PACKAGE,
        edit_id="edit-1",
        mode="live",
        state="open",
    )
    db.add(edit)
    db.flush()
    db.add(
        GooglePlayConnection(
            application_id=app_id,
            mode="live",
            package_name=PACKAGE,
            active_edit_job_id=create_job.id,
        )
    )
    db.add(
        GooglePlayPackageLock(
            package_name=PACKAGE,
            credential_identity_hash="c" * 64,
            publishing_job_id=create_job.id,
            state="blocked",
        )
    )
    db.add(
        PlayConsolePackageLease(
            package_name=PACKAGE, owner_kind="publishing", owner_id=create_job.id, state="blocked"
        )
    )

    def operation(name, state="unknown"):
        job = PublishingJob(
            application_id=app_id,
            manifest_id=manifest.id,
            mode="live",
            idempotency_key=name,
            operation=name,
            operation_payload={"edit_session_id": edit.id},
            state=state,
        )
        db.add(job)
        db.flush()
        db.add(
            ExternalOperationAttempt(
                application_id=app_id,
                job_id=job.id,
                operation=name,
                idempotency_key=name,
                request_fingerprint="f" * 64,
                state="unknown",
            )
        )
        return job

    return manifest, create_job, edit, operation


def _reconcile(env, manifest, job, status="release_present"):
    return env.client.post(
        env.root + f"/google-play/manifests/{manifest.id}/manual-reconciliation",
        headers=env.headers,
        json={
            "publishing_job_id": job.id,
            "package_name": PACKAGE,
            "manifest_fingerprint": manifest.fingerprint,
            "observed_status": status,
            "observed_track": "internal",
            "observed_version_code": 2,
            "evidence_note": "Verified the internal track release in Play Console manually.",
            "developer_confirmed": True,
            "confirm_package_lock_release": True,
        },
    )


def test_manual_commit_reconciliation_releases_lock_owned_by_create_edit_job(env):
    with env.factory() as db:
        manifest, create_job, _edit, operation = _publishing_edit(db, env.app_id)
        commit = operation("commit_edit")
        db.commit()
    response = _reconcile(env, manifest, commit)
    assert response.status_code == 200, response.text
    assert response.json()["lock_released"] is True
    with env.factory() as db:
        assert db.get(PlayConsolePackageLease, PACKAGE).state == "released"
        assert db.query(GooglePlayPackageLock).one().state == "released"
        connection = db.query(GooglePlayConnection).one()
        assert connection.active_edit_job_id is None
        assert create_job.id


def test_sibling_uncertain_operation_keeps_publishing_lock_blocked(env):
    with env.factory() as db:
        manifest, _create, _edit, operation = _publishing_edit(db, env.app_id)
        operation("upload_aab")  # still unknown
        commit = operation("commit_edit")
        db.commit()
    response = _reconcile(env, manifest, commit)
    assert response.status_code == 200, response.text
    assert response.json()["lock_released"] is False
    with env.factory() as db:
        assert db.get(PlayConsolePackageLease, PACKAGE).state == "blocked"
        assert db.query(GooglePlayPackageLock).one().state == "blocked"
