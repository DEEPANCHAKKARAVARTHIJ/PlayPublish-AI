"""Task 11: deterministic, fully mocked end-to-end release-preparation workflow."""

from __future__ import annotations

import json

from fastapi.testclient import TestClient

from backend.database.models import (
    AnalysisReport,
    BrowserJob,
    BuildArtifact,
    OrchestrationAgentExecution,
    OrchestrationApprovalRequest,
    PublishingJob,
    ReleaseManifest,
)
from backend.orchestration import fixtures
from backend.tests.orchestration_support import (
    PASSWORD,
    SECRET,
    approve_assets,
    approve_listings,
    complete_compliance,
    engine_for,
    login,
    make_app,
    orch,  # noqa: F401 - pytest fixture
    run_detail,
    steps,
)


def _decide_gate(env, detail, kind="workflow_gate"):
    pending = [item for item in detail["approvals"] if item["kind"] == kind and item["state"] == "pending"]
    assert len(pending) == 1, detail["approvals"]
    gate = pending[0]
    refused = env.client.post(
        f"{env.base}/approvals/{gate['id']}/decision",
        headers=env.headers,
        json={"decision": "approve", "fingerprint": gate["fingerprint"], "acknowledge_no_external_authorization": False},
    )
    assert refused.status_code == 422
    approved = env.client.post(
        f"{env.base}/approvals/{gate['id']}/decision",
        headers=env.headers,
        json={"decision": "approve", "fingerprint": gate["fingerprint"], "acknowledge_no_external_authorization": True},
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["authorizes_external_action"] is False
    return gate


def test_complete_mocked_release_workflow_with_restart_approvals_export_and_invalidation(
    orch, monkeypatch  # noqa: F811
):
    env = orch
    # 1-2. Register application (fixture) and start one-click release preparation.
    started = env.client.post(
        f"{env.base}/orchestration/prepare-release",
        headers={**env.headers, "Idempotency-Key": "e2e-run-1"},
        json={"execution_mode": "simulated", "listing_languages": ["en-US"], "release_notes": {"en-US": "Fixture"}},
    )
    assert started.status_code == 201, started.text
    run = started.json()
    assert run["simulated"] is True and run["template_key"] == "publishing_dry_run"
    initial = steps(run)
    assert initial["resolve_repository"]["state"] == "queued"
    assert all(item["state"] == "waiting_dependencies" for key, item in initial.items() if key != "resolve_repository")

    # Run part of the workflow, then restart the whole application on the same database.
    for _ in range(3):
        env.engine.process_once()
    midway = steps(run_detail(env, run["id"]))
    assert midway["analyze_android"]["state"] == "completed"
    assert midway["generate_listing"]["state"] in {"queued", "completed"}
    env.client.__exit__(None, None, None)

    restarted_app = make_app(env.db_path)
    with TestClient(restarted_app) as client:
        env.client, env.headers = client, login(client)
        env.factory = restarted_app.state.session_factory
        engine = engine_for(restarted_app, "engine-after-restart")
        engine.run_until_idle()
        waiting = run_detail(env, run["id"])
        states = steps(waiting)
        # 3-7. Analysis, simulated build, listing, assets and compliance ran; gates wait for the developer.
        assert waiting["commit_sha"] == fixtures.fixture_commit(
            fixtures.fixture_files("Fixture Safari", "com.playpublish.fixture.fixturesafari", 1)
        )
        assert states["build_release"]["outputs"][0]["kind"] == "simulated_aab"
        assert states["build_release"]["outputs"][0]["details"]["publishing_eligible"] is False
        assert states["capture_gameplay"]["state"] == "skipped"
        assert states["approve_listing"]["state"] == "waiting_approval"
        assert states["approve_creative_assets"]["state"] == "waiting_approval"
        assert states["confirm_compliance"]["state"] == "waiting_developer_input"
        assert states["confirm_compliance"]["missing_inputs"]
        assert {item["kind"] for item in waiting["approvals"] if item["state"] == "pending"} == {
            "store_listing", "creative_asset", "compliance_confirmation",
        }
        assert all(not item["resolvable_here"] for item in waiting["approvals"])
        executions = {
            row.worker_id
            for row in env.factory().query(OrchestrationAgentExecution).filter_by(run_id=run["id"])
        }
        assert {"engine-a", "engine-after-restart"} <= executions

        # 8. Developer confirmations through each service's own approval endpoint.
        delegated = next(item for item in waiting["approvals"] if item["kind"] == "store_listing")
        refused = env.client.post(
            f"{env.base}/approvals/{delegated['id']}/decision",
            headers=env.headers,
            json={"decision": "approve", "fingerprint": delegated["fingerprint"], "acknowledge_no_external_authorization": True},
        )
        assert refused.status_code == 409 and "own service boundary" in refused.json()["detail"]
        approve_listings(env, waiting)
        approve_assets(env, waiting)
        report_id = states["prepare_compliance"]["outputs"][0]["ref_id"]
        complete_compliance(env, report_id, monkeypatch)

        # 9-10. QA review and simulated manifest, then the developer release gate.
        engine.run_until_idle()
        gated = run_detail(env, run["id"])
        gated_steps = steps(gated)
        assert gated_steps["qa_review"]["state"] == "completed"
        manifest = gated_steps["assemble_release_manifest"]["outputs"][0]
        assert manifest["kind"] == "simulated_release_manifest" and manifest["simulated"] is True
        assert manifest["details"]["manifest"]["live_eligible"] is False
        assert gated_steps["developer_release_approval"]["state"] == "waiting_approval"
        _decide_gate(env, gated)

        # 11. Publishing dry-run checks complete without any Google request.
        engine.run_until_idle()
        done = run_detail(env, run["id"])
        assert done["state"] == "completed", steps(done)
        dry_run = steps(done)["publishing_dry_run"]["output_summary"]
        assert dry_run["google_request_made"] is False and dry_run["external_mutation_performed"] is False
        assert done["readiness"]["simulated"] is True and done["readiness"]["live_eligible"] is False
        assert done["readiness"]["auto_publish"] is False

        # 12. Export workflow and audit evidence.
        exported = env.client.get(f"{env.base}/orchestration/runs/{run['id']}/export", headers=env.headers)
        assert exported.status_code == 200
        evidence = exported.json()
        text = json.dumps(evidence)
        assert PASSWORD not in text and SECRET not in text
        assert evidence["input_snapshot"]["execution_mode"] == "simulated"
        assert len(evidence["checkpoints"]) >= len(evidence["steps"])
        assert any(event["type"] == "run_created" for event in evidence["events"])
        assert evidence["input_references"]

        # Mock artifacts never qualify for live publishing.
        with env.factory() as db:
            assert db.query(BuildArtifact).count() == 0
            assert db.query(ReleaseManifest).count() == 0
            assert db.query(PublishingJob).count() == 0
            assert db.query(BrowserJob).count() == 0
            simulated_report = db.query(AnalysisReport).one()
            assert simulated_report.summary["simulated"] is True
        listing_id = steps(done)["generate_listing"]["outputs"][0]["ref_id"]
        forged = env.client.post(
            f"{env.base}/google-play/manifests",
            headers=env.headers,
            json={
                "artifact_id": manifest["ref_id"][:36],
                "analysis_report_id": simulated_report.id,
                "listing_version_id": listing_id,
                "compliance_report_id": report_id,
                "track": "internal",
            },
        )
        assert forged.status_code in {404, 409}

        # Upstream evidence change: a new upstream commit invalidates downstream outputs and approvals.
        original = fixtures.fixture_files

        def changed_upstream(name, package, revision):
            files = original(name, package, revision)
            files["app/src/main/kotlin/MainActivity.kt"] += "// upstream change\n"
            return files

        monkeypatch.setattr(fixtures, "fixture_files", changed_upstream)
        refreshed = env.client.post(
            f"{env.base}/orchestration/runs/{run['id']}/refresh-source", headers=env.headers
        )
        assert refreshed.status_code == 200, refreshed.text
        engine.run_until_idle()
        after = run_detail(env, run["id"])
        after_steps = steps(after)
        assert after["commit_sha"] != done["commit_sha"]
        assert after["state"] != "completed"
        assert after_steps["approve_listing"]["state"] == "waiting_approval"
        assert after_steps["developer_release_approval"]["state"] == "waiting_dependencies"
        assert after_steps["analyze_android"]["invalidation_reason"]
        old_refs = [ref for ref in after_steps["analyze_android"]["outputs"] if not ref["valid"]]
        assert old_refs and "Source commit changed" in old_refs[0]["invalidation_reason"]
        with env.factory() as db:
            stale = db.query(OrchestrationApprovalRequest).filter_by(run_id=run["id"], state="stale").count()
            assert stale >= 3
            assert db.query(AnalysisReport).count() == 2
        # Creative assets are bound to the release commit: the new commit gets new asset
        # versions, and their approval must be given again for this release.
        assert after_steps["approve_creative_assets"]["state"] == "waiting_approval"
        new_assets = [ref for ref in after_steps["generate_creative_assets"]["outputs"] if ref["valid"]]
        old_assets = [ref["ref_id"] for ref in steps(done)["generate_creative_assets"]["outputs"] if ref["valid"]]
        assert new_assets and all(ref["ref_id"] not in old_assets for ref in new_assets)
        assert all(ref["details"]["release_commit"] == after["commit_sha"] for ref in new_assets)
