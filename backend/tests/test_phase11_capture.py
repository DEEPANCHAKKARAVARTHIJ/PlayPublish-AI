"""Phase 11 Task 7: required gameplay capture can never be silently satisfied."""

from __future__ import annotations

import hashlib
from types import SimpleNamespace

from sqlalchemy import select

from backend.database.models import (
    Application,
    AssetVersion,
    BuildArtifact,
    BuildJob,
    CaptureJob,
    OrchestrationArtifactRef,
    OrchestrationStep,
)
from backend.orchestration import steps as handlers
from backend.settings import settings
from backend.tests.orchestration_support import orch  # noqa: F401 - pytest fixture
from backend.tests.test_phase10_fixes import SHA, _start, real_app  # noqa: F401

OTHER_SHA = "e" * 40


def _run_steps(env, run_id):
    with env.factory() as db:
        return {
            row.step_key: row
            for row in db.scalars(select(OrchestrationStep).where(OrchestrationStep.run_id == run_id))
        }


def test_required_capture_is_mandatory_and_its_failure_blocks_dependents(real_app):  # noqa: F811
    env = real_app
    required = _start(
        env, env.real_base, "prepare_release_package", "local", gameplay_capture="required"
    )
    assert required.status_code in (200, 201, 202), required.text
    capture = _run_steps(env, required.json()["id"])["capture_gameplay"]
    assert capture.optional is False
    with env.factory() as db:
        db.get(OrchestrationStep, capture.id).state = "failed"
        db.commit()
    assert env.engine._dependency_satisfied(_run_steps(env, required.json()["id"])["capture_gameplay"]) is False
    skipped_capture = SimpleNamespace(state="skipped", optional=False)
    assert env.engine._dependency_satisfied(skipped_capture) is True  # skip only when excluded


def test_capture_is_optional_only_when_explicitly_excluded(real_app):  # noqa: F811
    env = real_app
    run = _start(env, env.real_base, "prepare_release_package", "local", gameplay_capture="skip")
    assert run.status_code in (200, 201, 202), run.text
    assert _run_steps(env, run.json()["id"])["capture_gameplay"].optional is True


def _capture_fixture(env, tmp_path, *, commit=SHA, apk_sha="a" * 64, with_asset=True):
    with env.factory() as db:
        application = db.get(Application, env.real_id)
        build = BuildJob(
            application_id=application.id, repository_connection_id=env.connection_id,
            branch="main", commit_sha=SHA, status="completed", module_path=":app",
            variant="release", build_type="release",
            attempt_index=db.query(BuildJob).count() + 1,
        )
        db.add(build)
        db.flush()
        apk = BuildArtifact(
            job_id=build.id, artifact_type="apk", relative_path="app.apk", sha256="a" * 64,
            size_bytes=10, signed=False, validation={"application_id": "com.example.real"},
        )
        db.add(apk)
        job = CaptureJob(
            application_id=application.id, artifact_sha256=apk_sha, source_commit_sha=commit,
            device_profile={}, scenario_id="scenario", status="completed", device_serial="emulator-5554",
        )
        db.add(job)
        db.flush()
        asset_id = None
        if with_asset:
            root = tmp_path / "assets"
            root.mkdir(exist_ok=True)
            content = b"\x89PNG gameplay frame"
            name = f"frame-{job.id[:8]}.png"
            (root / name).write_bytes(content)
            asset = AssetVersion(
                application_id=application.id, kind="actual-gameplay-capture",
                relative_path=name, sha256=hashlib.sha256(content).hexdigest(),
                size_bytes=len(content), provenance={"capture_id": job.id},
            )
            db.add(asset)
            db.flush()
            asset_id = asset.id
        db.commit()
        return apk.id, job.id, asset_id


def _ctx(db, application, job_id, apk_id, refs=None, approved=None):
    refs = refs or {}
    approved = approved or []

    def lookup(step_key, kind=None):
        if step_key == "capture_gameplay":
            return refs.get("capture", [])
        if step_key == "approve_creative_assets":
            return approved
        return []

    return SimpleNamespace(
        db=db,
        application=application,
        run=SimpleNamespace(commit_sha=SHA, simulated=False),
        step=SimpleNamespace(external_id=job_id),
        options={"gameplay_capture": "required", "capture_apk_artifact_id": apk_id},
        refs=lookup,
        ref=lambda step_key, kind=None: None,
    )


def test_empty_capture_result_fails_instead_of_succeeding(real_app, tmp_path, monkeypatch):  # noqa: F811
    env = real_app
    monkeypatch.setattr(settings, "creative_asset_dir", str(tmp_path / "assets"))
    apk_id, job_id, _ = _capture_fixture(env, tmp_path, with_asset=False)
    with env.factory() as db:
        ctx = _ctx(db, db.get(Application, env.real_id), job_id, apk_id)
        outcome = handlers.capture_gameplay(ctx)
    assert outcome.status == "failed" and outcome.error_code == "capture_empty"


def test_capture_from_another_commit_or_apk_fails(real_app, tmp_path, monkeypatch):  # noqa: F811
    env = real_app
    monkeypatch.setattr(settings, "creative_asset_dir", str(tmp_path / "assets"))
    apk_id, job_id, _ = _capture_fixture(env, tmp_path, commit=OTHER_SHA)
    with env.factory() as db:
        outcome = handlers.capture_gameplay(_ctx(db, db.get(Application, env.real_id), job_id, apk_id))
    assert outcome.status == "failed" and outcome.error_code == "capture_binding"
    apk_id, job_id, _ = _capture_fixture(env, tmp_path, apk_sha="b" * 64)
    with env.factory() as db:
        outcome = handlers.capture_gameplay(_ctx(db, db.get(Application, env.real_id), job_id, apk_id))
    assert outcome.status == "failed" and outcome.error_code == "capture_binding"


def test_release_needs_approved_unmodified_gameplay_screenshots(real_app, tmp_path, monkeypatch):  # noqa: F811
    env = real_app
    monkeypatch.setattr(settings, "creative_asset_dir", str(tmp_path / "assets"))
    apk_id, job_id, asset_id = _capture_fixture(env, tmp_path)
    with env.factory() as db:
        application = db.get(Application, env.real_id)
        asset = db.get(AssetVersion, asset_id)
        capture_ref = SimpleNamespace(ref_id=asset.id, sha256=asset.sha256)
        no_refs = _ctx(db, application, job_id, apk_id)
        assert "no verified screenshot" in handlers.verify_gameplay_capture(no_refs, require_approval=True)
        unapproved = _ctx(db, application, job_id, apk_id, refs={"capture": [capture_ref]})
        assert handlers.verify_gameplay_capture(unapproved, require_approval=False) is None
        assert "approved" in handlers.verify_gameplay_capture(unapproved, require_approval=True)
        approved = _ctx(
            db, application, job_id, apk_id, refs={"capture": [capture_ref]}, approved=[capture_ref]
        )
        assert handlers.verify_gameplay_capture(approved, require_approval=True) is None
        (tmp_path / "assets" / asset.relative_path).write_bytes(b"tampered")
        assert "modified" in handlers.verify_gameplay_capture(approved, require_approval=True)


def test_manual_retry_starts_a_fresh_job_and_keeps_the_failed_one(real_app):  # noqa: F811
    env = real_app
    run = _start(env, env.real_base, "prepare_release_package", "local", gameplay_capture="skip").json()
    with env.factory() as db:
        step = db.scalar(
            select(OrchestrationStep).where(
                OrchestrationStep.run_id == run["id"], OrchestrationStep.step_key == "build_release"
            )
        )
        step.state, step.external_kind, step.external_id = "failed", "build_job", "dead-build-job"
        db.commit()
    retried = env.client.post(
        f"{env.real_base}/orchestration/runs/{run['id']}/steps/build_release/retry",
        headers=env.headers,
    )
    assert retried.status_code == 200, retried.text
    with env.factory() as db:
        step = db.scalar(
            select(OrchestrationStep).where(
                OrchestrationStep.run_id == run["id"], OrchestrationStep.step_key == "build_release"
            )
        )
        assert step.external_id is None or step.external_id != "dead-build-job"
        kept = db.scalar(
            select(OrchestrationArtifactRef).where(
                OrchestrationArtifactRef.step_id == step.id,
                OrchestrationArtifactRef.direction == "job",
                OrchestrationArtifactRef.ref_id == "dead-build-job",
            )
        )
        assert kept is not None
