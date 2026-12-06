"""Task 12: orchestration engine, registry, approvals, resources and isolation tests."""

from __future__ import annotations

import os
import threading
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import SecretStr
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.database.db import Base
from backend.database.models import (
    AnalysisJob,
    AnalysisReport,
    Application,
    BuildArtifact,
    BuildJob,
    ComplianceReport,
    OrchestrationAgentExecution,
    OrchestrationEvent,
    OrchestrationRun,
    OrchestrationStep,
    PlayConsolePackageLease,
    RepositoryConnection,
    SigningProfile,
    StoreListingVersion,
)
from backend.orchestration import steps as handlers
from backend.orchestration.engine import OrchestrationEngine
from backend.orchestration.registry import AGENTS, RetryPolicy
from backend.orchestration.templates import TEMPLATES, GraphError, StepSpec, topological_order
from backend.settings import settings
from backend.tests.orchestration_support import (
    ZERO_POLL,
    engine_for,
    orch,  # noqa: F401 - pytest fixture
    run_detail,
    steps,
)

SHA = "c" * 40


def _start(env, template="prepare_release_package", mode="simulated", key=None, **options):
    headers = {**env.headers, **({"Idempotency-Key": key} if key else {})}
    return env.client.post(
        f"{env.base}/orchestration/runs",
        headers=headers,
        json={"template_key": template, "execution_mode": mode, "options": options},
    )


def _step_row(env, run_id, key) -> OrchestrationStep:
    with env.factory() as db:
        return db.query(OrchestrationStep).filter_by(run_id=run_id, step_key=key).one()


class FakeGitHub:
    def commits(self, owner, repo, branch):
        return [{"commit_sha": SHA}]

    def commit(self, owner, repo, ref):
        return SHA


@pytest.fixture
def local_repo(orch, monkeypatch):  # noqa: F811
    """Local-mode repository with a fake read-only GitHub client and no network access."""
    monkeypatch.setattr("backend.integrations.github.configured_client", lambda: FakeGitHub())
    monkeypatch.setattr("backend.api.routes.configured_client", lambda: FakeGitHub())
    real = orch.client.post(
        "/api/v1/applications",
        headers=orch.headers,
        json={"name": "Real Game", "repository_url": "https://github.com/example/real-game"},
    ).json()
    assert real["simulated"] is False
    orch.app_id, orch.base = real["id"], f"/api/v1/applications/{real['id']}"
    with orch.factory() as db:
        connection = RepositoryConnection(
            application_id=orch.app_id, owner="example", repository="fixture",
            visibility="public", default_branch="main", repository_size_kb=10,
        )
        db.add(connection)
        db.commit()
        orch.connection_id = connection.id
    return orch


def _completed_local_analysis(env) -> str:
    from backend.analyzer.android import ANALYZER_VERSION

    with env.factory() as db:
        job = AnalysisJob(
            application_id=env.app_id, repository_connection_id=env.connection_id, branch="main",
            commit_sha=SHA, attempt_index=1, status="completed", analyzer_version=ANALYZER_VERSION,
        )
        db.add(job)
        db.flush()
        report = AnalysisReport(
            job_id=job.id, application_id=env.app_id, commit_sha=SHA, analyzer_version=ANALYZER_VERSION,
            summary={"summary": {"application_name": {"value": "Fixture Safari", "verification_status": "verified"}}},
        )
        db.add(report)
        db.commit()
        return report.id


# --- graph and registry -------------------------------------------------------------


def test_templates_are_valid_dags_in_dependency_order():
    assert len(TEMPLATES) == 8
    for template in TEMPLATES.values():
        order = template.graph()["order"]
        position = {key: index for index, key in enumerate(order)}
        for step in template.steps:
            assert all(position[dep] < position[step.key] for dep in step.depends_on)
    package = TEMPLATES["prepare_release_package"].graph()["order"]
    assert package.index("resolve_commit") < package.index("analyze_android") < package.index("build_release")
    assert package.index("qa_review") < package.index("assemble_release_manifest") < package.index(
        "developer_release_approval"
    )


@pytest.mark.parametrize(
    ("graph", "message"),
    [
        ((StepSpec("a", "quality_assurance", "A", ("b",)), StepSpec("b", "quality_assurance", "B", ("a",))), "cycle"),
        ((StepSpec("a", "quality_assurance", "A", ("a",)),), "itself"),
        ((StepSpec("a", "quality_assurance", "A", ("missing",)),), "unknown step"),
        ((StepSpec("a", "quality_assurance", "A"), StepSpec("a", "quality_assurance", "A")), "Duplicate"),
        ((StepSpec("a", "no_such_agent", "A"),), "unknown agent"),
    ],
)
def test_invalid_dependency_graphs_are_rejected(graph, message):
    with pytest.raises(GraphError, match=message):
        topological_order(graph)


def test_registry_exposes_every_agent_contract(orch):  # noqa: F811
    response = orch.client.get("/api/v1/orchestration/agents?mode=local", headers=orch.headers)
    assert response.status_code == 200
    agents = {item["key"]: item for item in response.json()}
    assert len(agents) == 9
    required = {
        "inputs", "outputs", "modes", "capability", "validation", "approvals", "cost",
        "retry", "timeout_seconds", "cancellation", "recovery",
    }
    for item in agents.values():
        assert required <= set(item)
        assert item["retry"]["max_attempts"] >= 1
    assert agents["google_play_api"]["external_mutation"] is False
    assert "ai_generation_cost" in agents["store_listing"]["approvals"]


# --- dependency execution, parallelism, failures --------------------------------------


def test_dependencies_gate_execution_and_independent_steps_run_in_parallel(orch, monkeypatch):  # noqa: F811
    env = orch
    run = _start(env).json()
    assert [key for key, item in steps(run).items() if item["state"] == "queued"] == ["resolve_repository"]
    for _ in range(3):
        env.engine.process_once()
    queued = {key for key, item in steps(run_detail(env, run["id"])).items() if item["state"] == "queued"}
    assert {"build_release", "generate_listing"} <= queued
    # Compliance waits for validated artifacts; creative assets wait for (optional) capture.
    assert not queued & {"prepare_compliance", "generate_creative_assets", "qa_review"}

    # Both handlers must be inside execution at the same time for the barrier to open.
    rendezvous = threading.Barrier(2, timeout=15)
    for key in ("build_release", "generate_listing"):
        original = handlers.HANDLERS[key]

        def concurrent(ctx, _original=original):
            rendezvous.wait()
            return _original(ctx)

        monkeypatch.setitem(handlers.HANDLERS, key, concurrent)
    start = threading.Barrier(2)

    def worker(name):
        engine = engine_for(env.app, name)
        start.wait()
        engine.execute_next()

    threads = [threading.Thread(target=worker, args=(f"parallel-{index}",)) for index in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    detail = steps(run_detail(env, run["id"]))
    assert detail["build_release"]["state"] == "completed"
    assert detail["generate_listing"]["state"] == "completed"
    with env.factory() as db:
        rows = db.query(OrchestrationAgentExecution).filter_by(run_id=run["id"]).all()
        workers = {row.worker_id for row in rows if row.worker_id.startswith("parallel-")}
        attempts = [(row.step_id, row.attempt_number) for row in rows]
    assert workers == {"parallel-0", "parallel-1"}
    assert len(attempts) == len(set(attempts)), "no step attempt executed twice"


def test_agent_failure_retries_with_backoff_then_succeeds_after_manual_retry(orch, monkeypatch):  # noqa: F811
    env = orch
    monkeypatch.setitem(AGENTS, "creative_assets", replace(AGENTS["creative_assets"], retry=RetryPolicy(2, 0)))
    original = handlers.HANDLERS["generate_creative_assets"]
    calls = {"count": 0}

    def flaky(ctx):
        calls["count"] += 1
        raise RuntimeError("renderer crashed with secret token=abc123456789")

    monkeypatch.setitem(handlers.HANDLERS, "generate_creative_assets", flaky)
    run = _start(env, template="generate_creative_assets").json()
    env.engine.run_until_idle()
    detail = run_detail(env, run["id"])
    step = steps(detail)["generate_creative_assets"]
    assert step["state"] == "failed" and calls["count"] == 2
    assert [item["outcome"] for item in step["executions"]] == ["retry_scheduled", "failed"]
    assert "abc123456789" not in str(detail)
    assert detail["state"] == "failed"

    monkeypatch.setitem(handlers.HANDLERS, "generate_creative_assets", original)
    retried = env.client.post(
        f"{env.base}/orchestration/runs/{run['id']}/steps/generate_creative_assets/retry", headers=env.headers
    )
    assert retried.status_code == 200, retried.text
    env.engine.run_until_idle()
    after = steps(run_detail(env, run["id"]))
    assert after["generate_creative_assets"]["state"] == "completed"
    assert after["approve_creative_assets"]["state"] == "waiting_approval"


def test_stale_simulated_artifact_is_detected(orch):  # noqa: F811
    env = orch
    run = _start(env, template="prepare_android_release").json()
    for _ in range(4):
        env.engine.process_once()
    build = steps(run_detail(env, run["id"]))["build_release"]
    assert build["state"] == "completed"
    path = Path(settings.orchestration_storage_dir).resolve() / build["outputs"][0]["details"]["relative_path"]
    path.write_bytes(b"tampered")
    env.engine.run_until_idle()
    validate = steps(run_detail(env, run["id"]))["validate_artifacts"]
    assert validate["state"] == "failed" and validate["error_code"] == "artifact_integrity"


# --- duplicates, cancellation, recovery ---------------------------------------------


def test_duplicate_workflows_and_idempotent_requests(orch):  # noqa: F811
    env = orch
    first = _start(env, template="analyze_repository", key="dup-1")
    assert first.status_code == 201 and first.json()["created"] is True
    replay = _start(env, template="analyze_repository", key="dup-1")
    assert replay.json()["id"] == first.json()["id"] and replay.json()["created"] is False
    conflict = _start(env, template="analyze_repository", key="dup-1", fixture_revision=2)
    assert conflict.status_code == 409
    second = _start(env, template="analyze_repository", key="dup-2")
    assert second.status_code == 409 and "active run" in second.json()["detail"]


def test_cancellation_propagates_to_queued_analysis(local_repo):
    env = local_repo
    run = _start(env, template="analyze_repository", mode="local").json()
    env.engine.run_until_idle()
    analysis = steps(run_detail(env, run["id"]))["analyze_android"]
    assert analysis["state"] == "waiting_external"
    job_id = analysis["external"]["id"]
    cancelled = env.client.post(f"{env.base}/orchestration/runs/{run['id']}/cancel", headers=env.headers)
    assert cancelled.status_code == 200
    assert cancelled.json()["state"] == "cancelled"
    assert steps(cancelled.json())["analyze_android"]["state"] == "cancelled"
    with env.factory() as db:
        job = db.get(AnalysisJob, job_id)
        assert job.status == "cancelled" and job.cancel_requested is True


def test_expired_lease_recovery_and_fencing_discards_stale_results(orch, monkeypatch):  # noqa: F811
    env = orch
    monkeypatch.setitem(AGENTS, "github_repository", replace(AGENTS["github_repository"], retry=RetryPolicy(3, 0)))
    run = _start(env, template="analyze_repository").json()
    step = _step_row(env, run["id"], "resolve_repository")
    worker_a = engine_for(env.app, "crashed-worker")
    generation, _ = worker_a._claim(step)
    with env.factory() as db:
        row = db.get(OrchestrationStep, step.id)
        row.lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
        db.commit()
    worker_b = engine_for(env.app, "recovering-worker")
    assert worker_b.recover_expired_leases() == 1
    assert _step_row(env, run["id"], "resolve_repository").state == "queued"
    # The crashed worker comes back late: its result must be discarded by fencing.
    worker_a._record(step.id, generation, handlers.StepOutcome("completed"), [], 1)
    assert _step_row(env, run["id"], "resolve_repository").state == "queued"
    with env.factory() as db:
        assert db.query(OrchestrationEvent).filter_by(event_type="stale_result_discarded").count() == 1
    worker_b.run_until_idle()
    assert run_detail(env, run["id"])["state"] == "completed"


def test_worker_loss_during_external_mutation_becomes_unknown_and_is_never_retried(orch, monkeypatch):  # noqa: F811
    env = orch
    monkeypatch.setitem(AGENTS, "github_repository", replace(AGENTS["github_repository"], external_mutation=True))
    run = _start(env, template="analyze_repository").json()
    step = _step_row(env, run["id"], "resolve_repository")
    engine_for(env.app, "lost")._claim(step)
    with env.factory() as db:
        db.get(OrchestrationStep, step.id).lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
        db.commit()
    env.engine.recover_expired_leases()
    assert _step_row(env, run["id"], "resolve_repository").state == "unknown_external_outcome"
    refused = env.client.post(
        f"{env.base}/orchestration/runs/{run['id']}/steps/resolve_repository/retry", headers=env.headers
    )
    assert refused.status_code == 409 and "never retried" in refused.json()["detail"]


def test_package_lock_conflict_reports_unknown_external_outcome(orch):  # noqa: F811
    env = orch
    with env.factory() as db:
        application = db.get(Application, env.app_id)
        application.package_name = "com.example.fixture"
        db.add(PlayConsolePackageLease(
            package_name="com.example.fixture", owner_kind="browser", owner_id="job-x", state="blocked",
        ))
        db.commit()
        ctx = SimpleNamespace(db=db, application=application, app_path=lambda suffix: suffix)
        outcome = handlers.publishing_dry_run(ctx)
    assert outcome.status == "unknown_external_outcome"
    assert outcome.approvals[0].kind == "manual_reconciliation"
    assert "blocked" in outcome.missing_inputs[0]


# --- configuration, cost and approvals ------------------------------------------------


def test_missing_build_configuration_pauses_with_explicit_missing_inputs(local_repo, monkeypatch):
    env = local_repo
    monkeypatch.setattr(settings, "build_worker_image", None)
    monkeypatch.setattr(settings, "build_validator_image", None)
    _completed_local_analysis(env)
    run = _start(env, template="prepare_android_release", mode="local").json()
    env.engine.run_until_idle()
    detail = run_detail(env, run["id"])
    build = steps(detail)["build_release"]
    assert build["state"] == "waiting_developer_input"
    assert any("BUILD_WORKER_IMAGE" in item for item in build["missing_inputs"])
    assert detail["state"] == "waiting_developer_input"
    with env.factory() as db:
        assert db.query(BuildJob).count() == 0


def test_paid_generation_needs_cost_authorization_and_respects_budget(local_repo, monkeypatch):
    env = local_repo
    monkeypatch.setattr(settings, "ai_mode", "openai")
    monkeypatch.setattr(settings, "openai_api_key", SecretStr("sk-test-orchestration-not-used"))
    monkeypatch.setattr(settings, "openai_model", "gpt-test")
    monkeypatch.setattr(settings, "ai_max_generation_cost_usd", 0.05)
    monkeypatch.setattr(settings, "ai_monthly_budget_usd", 0.01)
    import openai

    monkeypatch.setattr(openai, "OpenAI", lambda **_: (_ for _ in ()).throw(AssertionError("provider called")))
    _completed_local_analysis(env)
    run = _start(env, template="generate_store_listing", mode="local").json()
    env.engine.run_until_idle()
    detail = run_detail(env, run["id"])
    listing = steps(detail)["generate_listing"]
    assert listing["state"] == "waiting_approval"
    cost = next(item for item in detail["approvals"] if item["kind"] == "ai_generation_cost")
    assert cost["resolvable_here"] is True and cost["state"] == "pending"
    wrong = env.client.post(
        f"{env.base}/approvals/{cost['id']}/decision",
        headers=env.headers,
        json={"decision": "approve", "fingerprint": "0" * 64, "acknowledge_no_external_authorization": True},
    )
    assert wrong.status_code == 409
    approved = env.client.post(
        f"{env.base}/approvals/{cost['id']}/decision",
        headers=env.headers,
        json={"decision": "approve", "fingerprint": cost["fingerprint"], "acknowledge_no_external_authorization": True},
    )
    assert approved.status_code == 200, approved.text
    env.engine.run_until_idle()
    paused = steps(run_detail(env, run["id"]))["generate_listing"]
    assert paused["state"] == "waiting_developer_input"
    assert "Monthly AI budget" in paused["waiting_reason"]
    resources = env.client.get("/api/v1/orchestration/resources", headers=env.headers).json()
    assert resources["ai"]["workflow_estimated_usd"] == pytest.approx(0.05)


def test_simulated_mode_never_starts_paid_generation(orch, monkeypatch):  # noqa: F811
    env = orch
    monkeypatch.setattr(settings, "ai_mode", "openai")
    run = _start(env, template="generate_store_listing").json()
    env.engine.run_until_idle()
    listing = steps(run_detail(env, run["id"]))["generate_listing"]
    assert listing["state"] == "waiting_developer_input"
    assert "never start paid generation" in listing["waiting_reason"]


def test_approval_center_lists_independent_boundaries(orch):  # noqa: F811
    env = orch
    with env.factory() as db:
        db.add(SigningProfile(
            application_id=env.app_id, name="upload", key_alias="upload",
            store_password_env="STORE_PASS", key_password_env="KEY_PASS", test_only=False,
        ))
        db.commit()
    center = env.client.get(f"{env.base}/approvals", headers=env.headers).json()
    signing = [item for item in center["independent"] if item["kind"] == "release_signing"]
    assert signing and signing[0]["resolvable_here"] is False
    assert signing[0]["resolution_path"].endswith("/approve-production")
    assert "never authorize external actions" in center["policy"]
    assert set(center["kinds"]) >= {
        "release_signing", "ai_generation_cost", "store_listing", "creative_asset",
        "compliance_confirmation", "browser_action", "external_api_mutation", "edit_commit",
        "manual_reconciliation",
    }


# --- secrets and mock/live isolation ---------------------------------------------------


def test_secret_material_is_rejected_from_workflow_options(orch):  # noqa: F811
    response = _start(orch, release_notes={"en-US": "token=ghp_abcdefghijklmnopqrstuvwxyz0123456789"})
    assert response.status_code == 422


def test_live_preparation_is_gated_and_production_tracks_are_rejected(orch):  # noqa: F811
    assert AGENTS["google_play_api"].capability("live_preparation").available is False
    rejected = _start(orch, template="internal_testing_release", mode="live_preparation", target_track="production")
    assert rejected.status_code == 422
    local_not_allowed = _start(orch, template="internal_testing_release", mode="local")
    assert local_not_allowed.status_code == 422


def test_simulated_evidence_can_never_enter_a_release_manifest(orch):  # noqa: F811
    env = orch
    with env.factory() as db:
        db.get(Application, env.app_id).package_name = "com.example.fixture"
        connection = RepositoryConnection(
            application_id=env.app_id, owner="o", repository="r", visibility="public",
            default_branch="main", repository_size_kb=1,
        )
        db.add(connection)
        db.flush()
        job = AnalysisJob(
            application_id=env.app_id, repository_connection_id=connection.id, branch="main",
            commit_sha=SHA, attempt_index=1, status="completed",
        )
        db.add(job)
        db.flush()
        report = AnalysisReport(
            job_id=job.id, application_id=env.app_id, commit_sha=SHA, summary={"simulated": True},
        )
        build = BuildJob(
            application_id=env.app_id, repository_connection_id=connection.id, branch="main",
            commit_sha=SHA, variant="Release", build_type="aab", status="completed",
        )
        db.add_all([report, build])
        db.flush()
        artifact = BuildArtifact(
            job_id=build.id, artifact_type="aab", relative_path="x", sha256="d" * 64, size_bytes=1,
            validation={"simulated": True},
        )
        listing = StoreListingVersion(
            draft_id="draft", version_number=1, locale="en-US", content={}, application_id=env.app_id,
            source_commit_sha=SHA, analysis_report_id=report.id,
        )
        compliance = ComplianceReport(
            application_id=env.app_id, commit_sha=SHA, analysis_report_id=report.id,
            confirmed_facts_sha256="e" * 64, evidence_fingerprint="f" * 64, created_by="developer",
        )
        db.add_all([artifact, listing, compliance])
        db.commit()
        ids = (artifact.id, report.id, listing.id, compliance.id)
    response = env.client.post(
        f"{env.base}/google-play/manifests",
        headers=env.headers,
        json={
            "artifact_id": ids[0], "analysis_report_id": ids[1], "listing_version_id": ids[2],
            "compliance_report_id": ids[3], "track": "internal",
        },
    )
    assert response.status_code == 409
    assert "Simulated applications can never produce a release manifest" in response.json()["detail"]
    # Defence in depth: even on a real application, simulated evidence is refused.
    with env.factory() as db:
        db.get(Application, env.app_id).simulated = False
        db.commit()
    again = env.client.post(
        f"{env.base}/google-play/manifests",
        headers=env.headers,
        json={
            "artifact_id": ids[0], "analysis_report_id": ids[1], "listing_version_id": ids[2],
            "compliance_report_id": ids[3], "track": "internal",
        },
    )
    assert again.status_code == 409
    assert "Simulated workflow evidence" in again.json()["detail"]


def test_resources_endpoint_reports_limits_and_usage(orch):  # noqa: F811
    resources = orch.client.get("/api/v1/orchestration/resources", headers=orch.headers)
    assert resources.status_code == 200
    body = resources.json()
    assert body["builds"]["orchestration_slots"] == settings.orchestration_max_concurrent_builds
    assert body["browser_sessions"]["limit"] == settings.orchestration_max_browser_sessions
    assert "free_mb" in body["disk"]["orchestration"]
    assert body["workflows"]["limit"] == settings.orchestration_max_active_runs


def test_active_run_limit_is_enforced(orch, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "orchestration_max_active_runs", 1)
    assert _start(orch, template="analyze_repository").status_code == 201
    limited = _start(orch, template="generate_store_listing")
    assert limited.status_code == 429


# --- PostgreSQL concurrency -------------------------------------------------------------


@pytest.mark.skipif(not os.getenv("TEST_POSTGRES_URL"), reason="PostgreSQL service required")
def test_postgres_concurrent_step_claims_execute_each_attempt_once():
    engine = create_engine(os.environ["TEST_POSTGRES_URL"], pool_size=10)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    with factory() as db:
        application = Application(name="PG Orchestration", repository_url="https://github.com/example/pg", simulated=True)
        db.add(application)
        db.commit()
        run, _ = OrchestrationEngine(factory).create_run(
            db, application_id=application.id, template_key="analyze_repository",
            execution_mode="simulated", options={}, idempotency_key=f"pg-{application.id}",
            requested_by="test",
        )
        run_id = run.id
    OrchestrationEngine(factory).advance_run(run_id)
    with factory() as db:
        step = db.query(OrchestrationStep).filter_by(run_id=run_id, step_key="resolve_repository").one()
        db.expunge(step)
    results = []
    barrier = threading.Barrier(6)

    def contender(index):
        barrier.wait()
        results.append(OrchestrationEngine(factory, worker_id=f"pg-{index}", poll_seconds=ZERO_POLL)._claim(step))

    threads = [threading.Thread(target=contender, args=(index,)) for index in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    try:
        assert sum(1 for item in results if item) == 1
        with factory() as db:
            assert db.query(OrchestrationAgentExecution).filter_by(run_id=run_id).count() == 1
            duplicate_errors = 0
            for index in range(2):
                try:
                    OrchestrationEngine(factory).create_run(
                        db, application_id=run.application_id, template_key="analyze_repository",
                        execution_mode="simulated", options={}, idempotency_key=f"pg-dup-{index}",
                        requested_by="test",
                    )
                except Exception:  # noqa: BLE001 - active-run uniqueness
                    duplicate_errors += 1
            assert duplicate_errors == 2
    finally:
        with factory() as db:
            db.query(OrchestrationRun).filter_by(id=run_id).update({"state": "cancelled"})
            db.commit()
        engine.dispose()
