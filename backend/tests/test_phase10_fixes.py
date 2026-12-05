"""Phase 10 Task 1 regression tests for orchestration, isolation and release binding."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import SecretStr

from backend.analyzer.android import ANALYZER_VERSION
from backend.database.models import (
    AnalysisJob,
    AnalysisReport,
    Application,
    OrchestrationCostReservation,
    OrchestrationStep,
    RepositoryConnection,
    StoreListingApproval,
    StoreListingVersion,
)
from backend.orchestration import steps as handlers
from backend.publishing import ManifestRequest, _approved_localized_listings
from backend.settings import settings
from backend.tests.orchestration_support import (
    engine_for,
    orch,  # noqa: F401 - pytest fixture
    steps,
)

SHA = "c" * 40
NEW_SHA = "d" * 40


class FakeGitHub:
    sha = SHA

    def commits(self, owner, repo, branch):
        return [{"commit_sha": FakeGitHub.sha}]

    def commit(self, owner, repo, ref):
        return FakeGitHub.sha


@pytest.fixture
def real_app(orch, monkeypatch):  # noqa: F811
    FakeGitHub.sha = SHA
    monkeypatch.setattr("backend.integrations.github.configured_client", lambda: FakeGitHub())
    monkeypatch.setattr("backend.api.routes.configured_client", lambda: FakeGitHub())
    created = orch.client.post(
        "/api/v1/applications",
        headers=orch.headers,
        json={"name": "Real Game", "repository_url": "https://github.com/example/real-game"},
    ).json()
    orch.real_id, orch.real_base = created["id"], f"/api/v1/applications/{created['id']}"
    with orch.factory() as db:
        connection = RepositoryConnection(
            application_id=orch.real_id, owner="example", repository="real-game",
            visibility="public", default_branch="main", repository_size_kb=10,
        )
        db.add(connection)
        db.commit()
        orch.connection_id = connection.id
    return orch


def _report(env, application_id, connection_id, commit, *, simulated=False) -> str:
    with env.factory() as db:
        attempt = db.query(AnalysisJob).filter_by(application_id=application_id, commit_sha=commit).count()
        job = AnalysisJob(
            application_id=application_id, repository_connection_id=connection_id, branch="main",
            commit_sha=commit, attempt_index=attempt + 1, status="completed", analyzer_version=ANALYZER_VERSION,
        )
        db.add(job)
        db.flush()
        summary = {"summary": {"application_name": {"value": "Real Game", "verification_status": "verified"}}}
        if simulated:
            summary["simulated"] = True
        report = AnalysisReport(
            job_id=job.id, application_id=application_id, commit_sha=commit,
            analyzer_version=ANALYZER_VERSION, summary=summary,
        )
        db.add(report)
        db.commit()
        return report.id


def _start(env, base, template, mode, **options):
    return env.client.post(
        f"{base}/orchestration/runs",
        headers=env.headers,
        json={"template_key": template, "execution_mode": mode, "options": options},
    )


def _detail(env, base, run_id):
    return env.client.get(f"{base}/orchestration/runs/{run_id}", headers=env.headers).json()


# --- 1-2: paid generation authorization binding ---------------------------------------


def _openai(monkeypatch, model="gpt-test", ceiling=0.05):
    monkeypatch.setattr(settings, "ai_mode", "openai")
    monkeypatch.setattr(settings, "openai_api_key", SecretStr("sk-test-not-used"))
    monkeypatch.setattr(settings, "openai_model", model)
    monkeypatch.setattr(settings, "ai_max_generation_cost_usd", ceiling)
    monkeypatch.setattr(settings, "ai_monthly_budget_usd", 0.01)


def test_cost_authorization_is_bound_to_commit_inputs_model_and_ceiling(real_app, monkeypatch):
    env = real_app
    _openai(monkeypatch)
    _report(env, env.real_id, env.connection_id, SHA)
    run = _start(env, env.real_base, "generate_store_listing", "local").json()
    env.engine.run_until_idle()
    first = next(item for item in _detail(env, env.real_base, run["id"])["approvals"] if item["kind"] == "ai_generation_cost")
    assert first["details"]["commit_sha"] == SHA
    assert first["details"]["model"] == "gpt-test"
    assert first["details"]["max_cost_usd"] == pytest.approx(0.05)
    assert len(first["details"]["input_fingerprint"]) == 64

    # Raising the ceiling or switching the model creates a new request; the old scope is refused.
    _openai(monkeypatch, model="gpt-test-2", ceiling=0.10)
    refused = env.client.post(
        f"{env.real_base}/approvals/{first['id']}/decision",
        headers=env.headers,
        json={"decision": "approve", "fingerprint": first["fingerprint"], "acknowledge_no_external_authorization": True},
    )
    assert refused.status_code == 409
    env.engine.run_until_idle()
    approvals = _detail(env, env.real_base, run["id"])["approvals"]
    pending = [item for item in approvals if item["kind"] == "ai_generation_cost" and item["state"] == "pending"]
    assert len(pending) == 1 and pending[0]["details"]["model"] == "gpt-test-2"
    assert pending[0]["fingerprint"] != first["fingerprint"]


def test_source_invalidation_releases_cost_authorizations(real_app, monkeypatch):
    env = real_app
    _openai(monkeypatch)
    _report(env, env.real_id, env.connection_id, SHA)
    run = _start(env, env.real_base, "generate_store_listing", "local").json()
    env.engine.run_until_idle()
    cost = next(item for item in _detail(env, env.real_base, run["id"])["approvals"] if item["kind"] == "ai_generation_cost")
    approved = env.client.post(
        f"{env.real_base}/approvals/{cost['id']}/decision",
        headers=env.headers,
        json={"decision": "approve", "fingerprint": cost["fingerprint"], "acknowledge_no_external_authorization": True},
    )
    assert approved.status_code == 200
    FakeGitHub.sha = NEW_SHA
    _report(env, env.real_id, env.connection_id, NEW_SHA)
    assert env.client.post(f"{env.real_base}/orchestration/runs/{run['id']}/refresh-source", headers=env.headers).status_code == 200
    env.engine.run_until_idle()
    with env.factory() as db:
        rows = db.query(OrchestrationCostReservation).filter_by(run_id=run["id"]).all()
        old = [row for row in rows if row.commit_sha == SHA]
        new = [row for row in rows if row.commit_sha == NEW_SHA]
        assert old and all(row.state == "released" for row in old)
        assert new and all(row.state == "requested" for row in new)


# --- 3-4: simulated isolation -------------------------------------------------------------


def test_simulated_and_real_applications_are_fully_isolated(real_app):
    env = real_app
    assert _start(env, env.real_base, "analyze_repository", "simulated").status_code == 422
    assert _start(env, env.base, "analyze_repository", "local").status_code == 422
    for path, body in (
        ("/repository/validate", None),
        ("/analysis", {"commit_sha": SHA}),
        ("/builds", {"commit_sha": SHA, "variant": "release", "artifact_type": "aab"}),
    ):
        response = env.client.post(env.base + path, headers=env.headers, json=body)
        assert response.status_code == 409, (path, response.text)
        assert "Simulated applications are isolated" in response.json()["detail"]
    listed = env.client.get("/api/v1/applications", headers=env.headers).json()
    assert {item["simulated"] for item in listed} == {True, False}


def test_simulated_reports_never_become_default_evidence_for_real_applications(real_app):
    env = real_app
    _report(env, env.real_id, env.connection_id, SHA, simulated=True)
    profile = env.client.get(f"{env.real_base}/store-listing/profile", headers=env.headers).json()
    assert profile["source_commit_sha"] is None
    compliance = env.client.post(f"{env.real_base}/compliance", headers=env.headers, json={})
    assert compliance.status_code == 201
    assert compliance.json()["analysis_report_id"] is None
    real_report = _report(env, env.real_id, env.connection_id, SHA)
    profile = env.client.get(f"{env.real_base}/store-listing/profile", headers=env.headers).json()
    assert profile["analysis_report_id"] == real_report


# --- 5-6: job references and cancellation reconciliation ---------------------------------


def test_invalidation_preserves_service_job_references(real_app):
    env = real_app
    run = _start(env, env.real_base, "analyze_repository", "local").json()
    env.engine.run_until_idle()
    analysis = steps(_detail(env, env.real_base, run["id"]))["analyze_android"]
    old_job = analysis["external"]["id"]
    assert analysis["service_jobs"][0]["ref_id"] == old_job
    FakeGitHub.sha = NEW_SHA
    env.client.post(f"{env.real_base}/orchestration/runs/{run['id']}/refresh-source", headers=env.headers)
    env.engine.run_until_idle()
    after = steps(_detail(env, env.real_base, run["id"]))["analyze_android"]
    preserved = {item["ref_id"]: item for item in after["service_jobs"]}
    assert old_job in preserved and preserved[old_job]["valid"] is False
    assert "Source commit changed" in preserved[old_job]["invalidation_reason"]
    assert after["external"]["id"] != old_job
    with env.factory() as db:
        assert db.get(AnalysisJob, old_job).status == "cancelled"


def test_cancellation_waits_for_running_jobs_before_releasing_the_run(real_app):
    env = real_app
    run = _start(env, env.real_base, "analyze_repository", "local").json()
    env.engine.run_until_idle()
    job_id = steps(_detail(env, env.real_base, run["id"]))["analyze_android"]["external"]["id"]
    with env.factory() as db:
        db.get(AnalysisJob, job_id).status = "running"  # an analysis worker owns it
        db.commit()
    cancelled = env.client.post(f"{env.real_base}/orchestration/runs/{run['id']}/cancel", headers=env.headers).json()
    assert cancelled["state"] not in {"cancelled", "completed", "failed"}
    assert steps(cancelled)["analyze_android"]["state"] == "cancelling"
    assert "Cancelling" in cancelled["progress"]
    with env.factory() as db:
        job = db.get(AnalysisJob, job_id)
        assert job.cancel_requested is True
        job.status = "cancelled"  # the worker observed cancel_requested and stopped
        db.commit()
    env.engine.advance_run(run["id"])
    final = _detail(env, env.real_base, run["id"])
    assert final["state"] == "cancelled"
    assert steps(final)["analyze_android"]["state"] == "cancelled"


# --- 7: concurrency limit and fencing ------------------------------------------------------


def test_concurrency_limit_is_enforced_atomically_with_step_slots(orch, monkeypatch):  # noqa: F811
    env = orch
    monkeypatch.setattr(settings, "orchestration_max_concurrent_steps", 1)
    run = env.client.post(
        f"{env.base}/orchestration/runs",
        headers=env.headers,
        json={"template_key": "prepare_release_package", "execution_mode": "simulated", "options": {}},
    ).json()
    for _ in range(3):
        env.engine.process_once()
    with env.factory() as db:
        ready = db.query(OrchestrationStep).filter_by(run_id=run["id"], state="queued").all()
        for step in ready:
            db.expunge(step)
    assert len(ready) >= 2
    first = engine_for(env.app, "slot-a")._claim(ready[0])
    second = engine_for(env.app, "slot-b")._claim(ready[1])
    assert first is not None and second is None, "only one step may run at the concurrency limit"


# --- 8-9: gameplay capture integration ----------------------------------------------------


def test_gameplay_capture_pauses_for_missing_prerequisites_and_is_never_simulated(orch, monkeypatch):  # noqa: F811
    env = orch
    simulated_capture = env.client.post(
        f"{env.base}/orchestration/runs",
        headers=env.headers,
        json={"template_key": "prepare_release_package", "execution_mode": "simulated", "options": {"gameplay_capture": "required"}},
    )
    assert simulated_capture.status_code == 422
    monkeypatch.setattr("backend.api.routes.detect_adb_devices", lambda: {"adb_path": None, "devices": []})
    with env.factory() as db:
        application = db.get(Application, env.app_id)
        base = {"db": db, "application": application, "step": SimpleNamespace(external_id=None)}
        skipped = handlers.capture_gameplay(handlers.StepContext(
            inputs={}, run=SimpleNamespace(input_snapshot={"options": {}}, commit_sha=SHA, simulated=False), **base,
        ))
        assert skipped.status == "skipped" and skipped.summary["gameplay_screenshots"] == 0
        required = handlers.capture_gameplay(handlers.StepContext(
            inputs={},
            run=SimpleNamespace(input_snapshot={"options": {"gameplay_capture": "required"}}, commit_sha=SHA, simulated=False),
            **base,
        ))
    assert required.status == "waiting_developer_input"
    text = " ".join(required.missing_inputs)
    for expected in ("ADB", "APK", "device", "scenario"):
        assert expected in text


def test_public_capture_endpoint_rejects_worker_only_fields(orch):  # noqa: F811
    response = orch.client.post(
        f"{orch.base}/screenshot-captures",
        headers=orch.headers,
        json={"scenario_id": "x", "artifact_id": "y", "_capture_job_id": "z", "_capture_worker_id": "w"},
    )
    assert response.status_code in {404, 422}
    from backend.api.routes import run_screenshot_capture

    with orch.factory() as db, pytest.raises(HTTPException) as caught:
        run_screenshot_capture(orch.app_id, {"_capture_job_id": "z", "scenario_id": None}, db, "x")
    assert caught.value.status_code in {404, 422}


# --- 10-11: localized listings and release-bound assets -----------------------------------


def _listing(db, app_id, locale, commit, report_id, *, approved=True):
    from backend.publishing import _canonical

    content = {"title": f"Game {locale}", "short_description": "Short", "full_description": "Full"}
    version = StoreListingVersion(
        draft_id=f"draft-{locale}-{uuid4().hex[:8]}", version_number=1, locale=locale, content=content,
        application_id=app_id, source_commit_sha=commit, analysis_report_id=report_id,
        content_sha256=_canonical(content), provenance_verified=True,
        approved_at=datetime.now(UTC) if approved else None,
    )
    db.add(version)
    db.flush()
    if approved:
        db.add(StoreListingApproval(version_id=version.id, content_sha256=version.content_sha256, approved_by="developer"))
    return version


def test_manifest_accepts_one_approved_listing_per_locale_for_the_same_commit(real_app):
    env = real_app
    report_id = _report(env, env.real_id, env.connection_id, SHA)
    with env.factory() as db:
        app = db.get(Application, env.real_id)
        primary = _listing(db, app.id, "en-US", SHA, report_id)
        spanish = _listing(db, app.id, "es-ES", SHA, report_id)
        duplicate = _listing(db, app.id, "en-US", SHA, report_id)
        other_commit = _listing(db, app.id, "fr-FR", NEW_SHA, report_id)
        unapproved = _listing(db, app.id, "hi-IN", SHA, report_id, approved=False)
        db.commit()

        def request(*ids):
            return ManifestRequest(
                artifact_id="a", analysis_report_id=report_id, listing_version_id=primary.id,
                additional_listing_version_ids=list(ids), compliance_report_id="c", track="internal",
            )

        assert [item.locale for item in _approved_localized_listings(db, app, primary, request(spanish.id))] == ["es-ES"]
        for bad in (duplicate.id, other_commit.id, unapproved.id):
            with pytest.raises(HTTPException) as caught:
                _approved_localized_listings(db, app, primary, request(bad))
            assert caught.value.status_code == 409


def test_generated_assets_are_bound_to_one_release(orch):  # noqa: F811
    env = orch
    run_id = "12345678-1234-1234-1234-123456789012"

    def generate(commit):
        return env.client.post(
            f"{env.base}/assets/generate",
            headers=env.headers,
            json={"kind": "icon", "template": "puzzle", "title": "Fixture", "release_binding": {"run_id": run_id, "commit_sha": commit}},
        )

    first, again, other = generate(SHA), generate(SHA), generate(NEW_SHA)
    assert first.status_code == 201 and again.json()["id"] == first.json()["id"]
    assert other.json()["id"] != first.json()["id"]
    assert first.json()["provenance"]["release_binding"]["commit_sha"] == SHA
    invalid = env.client.post(
        f"{env.base}/assets/generate",
        headers=env.headers,
        json={"kind": "icon", "template": "puzzle", "release_binding": {"commit_sha": "zz"}},
    )
    assert invalid.status_code == 422
