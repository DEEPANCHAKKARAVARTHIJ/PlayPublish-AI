"""Orchestration, approval-center and resource API."""

from __future__ import annotations

import json
import os
import re
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend.api.auth import current_user
from backend.creative_assets import TEMPLATES as CREATIVE_TEMPLATES
from backend.database.db import get_db
from backend.database.models import (
    ORCHESTRATION_ACTIVE_RUN_STATES,
    AIUsageMonth,
    Application,
    BrowserJob,
    BrowserSession,
    BuildJob,
    CaptureDeviceLease,
    OrchestrationAgentExecution,
    OrchestrationApprovalRequest,
    OrchestrationArtifactRef,
    OrchestrationCheckpoint,
    OrchestrationCostReservation,
    OrchestrationDefinition,
    OrchestrationEvent,
    OrchestrationResourceLock,
    OrchestrationRun,
    OrchestrationStep,
    OrchestrationStepDependency,
    PlayConsolePackageLease,
    PublishingJob,
    SigningProfile,
    utc_now,
)
from backend.orchestration.engine import TERMINAL_RUN_STATES, OrchestrationEngine
from backend.orchestration.registry import AGENTS, EXECUTION_MODES, MODE_DESCRIPTIONS
from backend.orchestration.templates import TEMPLATES
from backend.security.secrets import contains_secret_material, redact_secrets
from backend.settings import settings

router = APIRouter()
LOCALES = Literal["en-US", "en-GB", "hi-IN", "ta-IN", "es-ES", "fr-FR"]
NON_DELEGATED_KINDS = {"workflow_gate", "ai_generation_cost"}
APPROVAL_KINDS = (
    "release_signing",
    "ai_generation_cost",
    "store_listing",
    "creative_asset",
    "compliance_confirmation",
    "browser_action",
    "external_api_mutation",
    "edit_commit",
    "manual_reconciliation",
    "workflow_gate",
)


class WorkflowOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    branch: str | None = Field(default=None, min_length=1, max_length=255, pattern=r"^[A-Za-z0-9._/-]+$")
    commit_sha: str | None = Field(default=None, pattern=r"^[0-9a-f]{40}$")
    module_path: str = Field(default=":app", pattern=r"^:(?:[A-Za-z0-9_-]+(?::[A-Za-z0-9_-]+)*)?$")
    variant: str = Field(default="release", pattern=r"^[A-Za-z][A-Za-z0-9]*$")
    signing_profile_id: str | None = Field(default=None, pattern=r"^[0-9a-fA-F-]{36}$")
    listing_languages: list[LOCALES] = Field(default_factory=lambda: ["en-US"], min_length=1, max_length=6)
    creative_template: str = Field(default="clean-gameplay-showcase", max_length=60)
    compliance_profile: Literal["evidence_bound_default", "families_review"] = "evidence_bound_default"
    # Phase 9 never targets production; live preparation is limited to internal testing.
    target_track: Literal["internal"] = "internal"
    release_notes: dict[str, str] = Field(default_factory=dict, max_length=10)
    fixture_revision: int = Field(default=1, ge=1, le=1000)
    # Gameplay capture through the existing capture worker; every input is explicit.
    gameplay_capture: Literal["skip", "required"] = "skip"
    capture_apk_artifact_id: str | None = Field(default=None, pattern=r"^[0-9a-fA-F-]{36}$")
    capture_device_serial: str | None = Field(default=None, min_length=1, max_length=255, pattern=r"^[A-Za-z0-9._:-]+$")
    capture_scenario_id: str | None = Field(default=None, pattern=r"^[0-9a-fA-F-]{36}$")
    confirm_physical_device: bool = False

    @field_validator("creative_template")
    @classmethod
    def known_template(cls, value: str) -> str:
        if value not in CREATIVE_TEMPLATES:
            raise ValueError("Unknown creative template")
        return value

    @field_validator("listing_languages")
    @classmethod
    def unique_languages(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("Listing languages must be unique")
        return value

    @field_validator("release_notes")
    @classmethod
    def bounded_notes(cls, value: dict[str, str]) -> dict[str, str]:
        for locale, note in value.items():
            if not re.fullmatch(r"[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*", locale) or len(note) > 500:
                raise ValueError("Release notes need valid locales and at most 500 characters")
        return value


class RunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    template_key: str = Field(min_length=3, max_length=80)
    execution_mode: Literal["simulated", "local", "live_preparation"]
    options: WorkflowOptions = Field(default_factory=WorkflowOptions)


class PrepareReleaseRequest(WorkflowOptions):
    execution_mode: Literal["simulated", "local", "live_preparation"] = "simulated"


class ApprovalDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["approve", "reject"]
    fingerprint: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    acknowledge_no_external_authorization: bool


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.isoformat()


def _app(db: Session, application_id: str) -> Application:
    row = db.get(Application, application_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Application not found")
    return row


def _run(db: Session, application_id: str, run_id: str) -> OrchestrationRun:
    row = db.get(OrchestrationRun, run_id)
    if row is None or row.application_id != application_id:
        raise HTTPException(status_code=404, detail="Workflow run not found")
    return row


def _engine(request: Request) -> OrchestrationEngine:
    return OrchestrationEngine(request.app.state.session_factory)


def _ref_json(row: OrchestrationArtifactRef) -> dict:
    return {
        "id": row.id,
        "direction": row.direction,
        "kind": row.ref_kind,
        "ref_id": row.ref_id,
        "sha256": row.sha256,
        "commit_sha": row.commit_sha,
        "simulated": row.simulated,
        "valid": row.valid,
        "invalidation_reason": row.invalidation_reason,
        "details": row.details,
    }


def _approval_json(row: OrchestrationApprovalRequest) -> dict:
    return {
        "id": row.id,
        "run_id": row.run_id,
        "step_id": row.step_id,
        "kind": row.approval_kind,
        "subject_kind": row.subject_kind,
        "subject_id": row.subject_id,
        "fingerprint": row.subject_fingerprint,
        "delegated": row.delegated,
        "resolvable_here": not row.delegated and row.approval_kind in NON_DELEGATED_KINDS,
        "resolution_path": row.resolution_path,
        "state": row.state,
        "summary": row.summary,
        "details": row.details,
        "requested_at": _iso(row.requested_at),
        "resolved_at": _iso(row.resolved_at),
        "resolved_by": row.resolved_by,
        "authorizes_external_action": False,
    }


def _run_summary(row: OrchestrationRun) -> dict:
    return {
        "id": row.id,
        "application_id": row.application_id,
        "template_key": row.template_key,
        "template_name": TEMPLATES[row.template_key].name if row.template_key in TEMPLATES else row.template_key,
        "execution_mode": row.execution_mode,
        "mode_description": MODE_DESCRIPTIONS.get(row.execution_mode),
        "simulated": row.simulated,
        "state": row.state,
        "progress": row.progress,
        "commit_sha": row.commit_sha,
        "readiness": row.readiness,
        "error_code": row.error_code,
        "cancel_requested": row.cancel_requested,
        "requested_by": row.requested_by,
        "created_at": _iso(row.created_at),
        "started_at": _iso(row.started_at),
        "completed_at": _iso(row.completed_at),
        "options": row.input_snapshot.get("options", {}),
        "input_fingerprint": row.input_fingerprint,
    }


def _run_detail(db: Session, run: OrchestrationRun) -> dict:
    steps = list(
        db.scalars(
            select(OrchestrationStep)
            .where(OrchestrationStep.run_id == run.id)
            .order_by(OrchestrationStep.order_index)
        )
    )
    by_id = {step.id: step for step in steps}
    deps: dict[str, list[str]] = {step.id: [] for step in steps}
    for edge in db.scalars(
        select(OrchestrationStepDependency).where(OrchestrationStepDependency.run_id == run.id)
    ):
        deps[edge.step_id].append(by_id[edge.depends_on_step_id].step_key)
    refs: dict[str, list[dict]] = {}
    jobs: dict[str, list[dict]] = {}
    for ref in db.scalars(
        select(OrchestrationArtifactRef)
        .where(
            OrchestrationArtifactRef.run_id == run.id,
            OrchestrationArtifactRef.direction.in_(("output", "job")),
        )
        .order_by(OrchestrationArtifactRef.created_at)
    ):
        target = jobs if ref.direction == "job" else refs
        target.setdefault(ref.step_id, []).append(_ref_json(ref))
    executions: dict[str, list[dict]] = {}
    for item in db.scalars(
        select(OrchestrationAgentExecution)
        .where(OrchestrationAgentExecution.run_id == run.id)
        .order_by(OrchestrationAgentExecution.attempt_number)
    ):
        executions.setdefault(item.step_id, []).append(
            {
                "attempt": item.attempt_number,
                "outcome": item.outcome,
                "worker_id": item.worker_id[:8],
                "error_code": item.error_code,
                "retry_at": _iso(item.retry_at),
                "started_at": _iso(item.started_at),
                "finished_at": _iso(item.finished_at),
                "duration_ms": item.duration_ms,
                "simulated": item.simulated,
            }
        )
    approvals = [
        _approval_json(row)
        for row in db.scalars(
            select(OrchestrationApprovalRequest)
            .where(OrchestrationApprovalRequest.run_id == run.id)
            .order_by(OrchestrationApprovalRequest.requested_at)
        )
    ]
    events = [
        {
            "id": row.id,
            "step_id": row.step_id,
            "type": row.event_type,
            "message": row.message,
            "created_at": _iso(row.created_at),
        }
        for row in db.scalars(
            select(OrchestrationEvent)
            .where(OrchestrationEvent.run_id == run.id)
            .order_by(OrchestrationEvent.created_at.desc())
            .limit(200)
        )
    ]
    costs = [
        {
            "operation": row.operation_key,
            "provider": row.provider,
            "model": row.model,
            "estimated_usd": row.estimated_usd,
            "reported_usd": row.reported_usd,
            "cost_is_estimate": row.cost_is_estimate,
            "state": row.state,
        }
        for row in db.scalars(
            select(OrchestrationCostReservation).where(OrchestrationCostReservation.run_id == run.id)
        )
    ]
    return {
        **_run_summary(run),
        "steps": [
            {
                "id": step.id,
                "key": step.step_key,
                "name": step.name,
                "agent": step.agent_key,
                "agent_name": AGENTS[step.agent_key].name,
                "state": step.state,
                "optional": step.optional,
                "depends_on": sorted(deps[step.id]),
                "attempt_count": step.attempt_count,
                "max_attempts": step.max_attempts,
                "waiting_reason": step.waiting_reason,
                "missing_inputs": step.missing_inputs or [],
                "error_code": step.error_code,
                "error_message": step.error_message,
                "external": {"kind": step.external_kind, "id": step.external_id}
                if step.external_id
                else None,
                "output_summary": step.output_summary,
                "outputs": refs.get(step.id, []),
                "service_jobs": jobs.get(step.id, []),
                "started_at": _iso(step.started_at),
                "duration_ms": sum(item["duration_ms"] or 0 for item in executions.get(step.id, [])) or None,
                "executions": executions.get(step.id, []),
                "invalidation_reason": step.invalidation_reason,
                "next_attempt_at": _iso(step.next_attempt_at),
                "completed_at": _iso(step.completed_at),
                "retryable": step.state == "failed",
            }
            for step in steps
        ],
        "approvals": approvals,
        "events": events,
        "costs": costs,
        "graph": db.get(OrchestrationDefinition, run.definition_id).graph,
    }


# ------------------------------------------------------------------ catalog


@router.get("/orchestration/agents")
def list_agents(mode: str | None = None, _: str = Depends(current_user)) -> list[dict]:
    if mode and mode not in EXECUTION_MODES:
        raise HTTPException(status_code=422, detail="Unknown execution mode")
    return [spec.describe(mode or "simulated") for spec in AGENTS.values()]


@router.get("/orchestration/templates")
def list_templates(_: str = Depends(current_user)) -> list[dict]:
    return [
        {
            "key": template.key,
            "name": template.name,
            "description": template.description,
            "modes": list(template.modes),
            "graph": template.graph(),
            "fingerprint": template.fingerprint(),
        }
        for template in TEMPLATES.values()
    ]


@router.get("/orchestration/execution-modes")
def execution_modes(_: str = Depends(current_user)) -> dict:
    return {"modes": MODE_DESCRIPTIONS, "auto_publish": False}


# ------------------------------------------------------------------ runs


def _start(
    request: Request,
    db: Session,
    application_id: str,
    template_key: str,
    mode: str,
    options: WorkflowOptions,
    user: str,
    idempotency_key: str | None,
) -> dict:
    _app(db, application_id)
    if contains_secret_material(options.model_dump_json()):
        raise HTTPException(status_code=422, detail="Workflow options cannot contain credentials")
    run, created = _engine(request).create_run(
        db,
        application_id=application_id,
        template_key=template_key,
        execution_mode=mode,
        options=options.model_dump(mode="json"),
        idempotency_key=idempotency_key or f"auto-{uuid4()}",
        requested_by=user,
    )
    _engine(request).advance_run(run.id)
    db.expire_all()
    return {**_run_detail(db, db.get(OrchestrationRun, run.id)), "created": created}


@router.post("/applications/{application_id}/orchestration/runs", status_code=201)
def start_workflow(
    application_id: str,
    payload: RunRequest,
    request: Request,
    db: Session = Depends(get_db),
    user: str = Depends(current_user),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
) -> dict:
    return _start(
        request, db, application_id, payload.template_key, payload.execution_mode,
        payload.options, user, idempotency_key,
    )


@router.post("/applications/{application_id}/orchestration/prepare-release", status_code=201)
def prepare_release(
    application_id: str,
    payload: PrepareReleaseRequest,
    request: Request,
    db: Session = Depends(get_db),
    user: str = Depends(current_user),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
) -> dict:
    """One-click release preparation. Runs safe local work; never publishes."""
    mode = payload.execution_mode
    template = "internal_testing_release" if mode == "live_preparation" else "publishing_dry_run"
    options = WorkflowOptions(**payload.model_dump(exclude={"execution_mode"}))
    return _start(request, db, application_id, template, mode, options, user, idempotency_key)


@router.get("/applications/{application_id}/orchestration/runs")
def list_runs(
    application_id: str, db: Session = Depends(get_db), _: str = Depends(current_user)
) -> list[dict]:
    _app(db, application_id)
    return [
        _run_summary(row)
        for row in db.scalars(
            select(OrchestrationRun)
            .where(OrchestrationRun.application_id == application_id)
            .order_by(OrchestrationRun.created_at.desc())
            .limit(50)
        )
    ]


@router.get("/applications/{application_id}/orchestration/runs/{run_id}")
def get_run(
    application_id: str,
    run_id: str,
    db: Session = Depends(get_db),
    _: str = Depends(current_user),
) -> dict:
    return _run_detail(db, _run(db, application_id, run_id))


@router.post("/applications/{application_id}/orchestration/runs/{run_id}/cancel")
def cancel_run(
    application_id: str,
    run_id: str,
    request: Request,
    db: Session = Depends(get_db),
    user: str = Depends(current_user),
) -> dict:
    run = _run(db, application_id, run_id)
    if run.state in TERMINAL_RUN_STATES:
        raise HTTPException(status_code=409, detail="Workflow run is already finished")
    run.cancel_requested = True
    OrchestrationEngine._event(db, run.id, None, "cancel_requested", f"Cancellation requested by {user}")
    db.commit()
    _engine(request).advance_run(run.id)
    db.expire_all()
    return _run_detail(db, db.get(OrchestrationRun, run.id))


@router.post("/applications/{application_id}/orchestration/runs/{run_id}/steps/{step_key}/retry")
def retry_step(
    application_id: str,
    run_id: str,
    step_key: str,
    request: Request,
    db: Session = Depends(get_db),
    user: str = Depends(current_user),
) -> dict:
    run = _run(db, application_id, run_id)
    step = db.scalar(
        select(OrchestrationStep).where(
            OrchestrationStep.run_id == run.id, OrchestrationStep.step_key == step_key
        )
    )
    if step is None:
        raise HTTPException(status_code=404, detail="Workflow step not found")
    if step.state == "unknown_external_outcome":
        raise HTTPException(
            status_code=409,
            detail="Unknown external outcomes are never retried; reconcile them manually first",
        )
    if step.state != "failed" or run.state == "cancelled":
        raise HTTPException(status_code=409, detail="Only a failed step of an active or failed run can be retried")
    step.state, step.error_code, step.error_message = "queued", None, None
    step.next_attempt_at = None
    step.max_attempts = max(step.max_attempts, step.attempt_count + 1)
    if step.external_kind and step.external_id:
        # Keep the failed job visible in the run history, then start a fresh service job:
        # re-reading the terminal job would fail the retry immediately.
        OrchestrationEngine._record_job_ref(db, run, step, step.external_kind, step.external_id)
        step.external_kind = step.external_id = None
    if run.state == "failed":
        run.state, run.completed_at = "running", None
    OrchestrationEngine._event(db, run.id, step.id, "manual_retry", f"{step.name} retry requested by {user}")
    try:
        db.commit()
    except Exception as exc:
        db.rollback()
        raise HTTPException(
            status_code=409, detail="Another active run of this workflow exists for the application"
        ) from exc
    _engine(request).advance_run(run.id)
    db.expire_all()
    return _run_detail(db, db.get(OrchestrationRun, run.id))


@router.post("/applications/{application_id}/orchestration/runs/{run_id}/refresh-source")
def refresh_source(
    application_id: str,
    run_id: str,
    request: Request,
    db: Session = Depends(get_db),
    user: str = Depends(current_user),
) -> dict:
    """Re-resolve the source commit; a changed SHA invalidates every dependent output."""
    run = _run(db, application_id, run_id)
    if run.state in TERMINAL_RUN_STATES and run.state != "completed":
        raise HTTPException(status_code=409, detail="Workflow run is finished")
    step = db.scalar(
        select(OrchestrationStep).where(
            OrchestrationStep.run_id == run.id, OrchestrationStep.step_key == "resolve_commit"
        )
    )
    if step is None or step.state in {"running", "queued"}:
        raise HTTPException(status_code=409, detail="Commit resolution is not refreshable now")
    step.state, step.next_attempt_at = "queued", None
    step.max_attempts = max(step.max_attempts, step.attempt_count + 1)
    if run.state == "completed":
        run.state, run.completed_at = "running", None
    OrchestrationEngine._event(db, run.id, step.id, "source_refresh", f"Source refresh requested by {user}")
    try:
        db.commit()
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="Another active run of this workflow exists") from exc
    _engine(request).advance_run(run.id)
    db.expire_all()
    return _run_detail(db, db.get(OrchestrationRun, run.id))


@router.get("/applications/{application_id}/orchestration/runs/{run_id}/export")
def export_run(
    application_id: str,
    run_id: str,
    db: Session = Depends(get_db),
    _: str = Depends(current_user),
) -> JSONResponse:
    run = _run(db, application_id, run_id)
    detail = _run_detail(db, run)
    detail["events"] = [
        {"type": row.event_type, "message": row.message, "details": row.details, "created_at": _iso(row.created_at)}
        for row in db.scalars(
            select(OrchestrationEvent)
            .where(OrchestrationEvent.run_id == run.id)
            .order_by(OrchestrationEvent.created_at)
        )
    ]
    detail["input_references"] = [
        _ref_json(row)
        for row in db.scalars(
            select(OrchestrationArtifactRef).where(
                OrchestrationArtifactRef.run_id == run.id,
                OrchestrationArtifactRef.direction == "input",
            )
        )
    ]
    detail["checkpoints"] = [
        {"step_id": row.step_id, "sequence": row.sequence, "label": row.label, "fingerprint": row.fingerprint}
        for row in db.scalars(
            select(OrchestrationCheckpoint)
            .where(OrchestrationCheckpoint.run_id == run.id)
            .order_by(OrchestrationCheckpoint.created_at)
        )
    ]
    detail["definition"] = {
        "template_key": run.template_key,
        "fingerprint": db.get(OrchestrationDefinition, run.definition_id).fingerprint,
    }
    detail["input_snapshot"] = run.input_snapshot
    detail["export_notice"] = (
        "Sanitized orchestration evidence. Contains record identifiers, checksums and state "
        "history only; no credentials, tokens, keystores or repository source."
    )
    detail["exported_at"] = datetime.now(UTC).isoformat()
    text = redact_secrets(json.dumps(detail, default=str), limit=5_000_000)
    return JSONResponse(
        content=json.loads(text),
        headers={"Content-Disposition": f'attachment; filename="workflow-{run.id}.json"'},
    )


# ------------------------------------------------------------------ approval center


def _independent_items(db: Session, application_id: str) -> list[dict]:
    """Pending approvals that live in other services' own boundaries (read-only here)."""
    items = []
    base = f"/applications/{application_id}"
    for profile in db.scalars(
        select(SigningProfile).where(
            SigningProfile.application_id == application_id,
            SigningProfile.test_only.is_(False),
            SigningProfile.production_approved_at.is_(None),
        )
    ):
        items.append({
            "kind": "release_signing", "subject_id": profile.id,
            "summary": f"Signing profile '{profile.name}' awaits production approval",
            "resolution_path": f"{base}/signing-profiles/{profile.id}/approve-production",
        })
    for job in db.scalars(
        select(BrowserJob).where(
            BrowserJob.application_id == application_id,
            BrowserJob.execution_mode == "live",
            BrowserJob.state.in_(("prepared", "awaiting_reapproval")),
        )
    ):
        items.append({
            "kind": "browser_action", "subject_id": job.id,
            "summary": f"Play Console {job.workflow_type} plan awaits {'re-' if job.state == 'awaiting_reapproval' else ''}approval",
            "resolution_path": f"{base}/play-console/jobs/{job.id}/approve",
        })
    for job in db.scalars(
        select(BrowserJob).where(BrowserJob.application_id == application_id, BrowserJob.state == "unknown")
    ):
        items.append({
            "kind": "manual_reconciliation", "subject_id": job.id,
            "summary": "Browser job outcome is unknown; reconcile with recorded evidence",
            "resolution_path": f"{base}/play-console/jobs/{job.id}/reconcile",
        })
    for job in db.scalars(
        select(PublishingJob).where(
            PublishingJob.application_id == application_id,
            PublishingJob.state.in_(("unknown", "blocked")),
        )
    ):
        items.append({
            "kind": "manual_reconciliation", "subject_id": job.id,
            "summary": f"Publishing operation '{job.operation}' has an unknown outcome",
            "resolution_path": f"{base}/google-play/manifests/{job.manifest_id}/manual-reconciliation",
        })
    for item in items:
        item.update({"state": "pending", "delegated": True, "resolvable_here": False,
                     "authorizes_external_action": False, "source": "independent_boundary"})
    return items


@router.get("/applications/{application_id}/approvals")
def approval_center(
    application_id: str, db: Session = Depends(get_db), _: str = Depends(current_user)
) -> dict:
    _app(db, application_id)
    rows = list(
        db.scalars(
            select(OrchestrationApprovalRequest)
            .where(OrchestrationApprovalRequest.application_id == application_id)
            .order_by(OrchestrationApprovalRequest.requested_at.desc())
            .limit(300)
        )
    )
    workflow = [_approval_json(row) for row in rows]
    return {
        "pending": [item for item in workflow if item["state"] == "pending"],
        "history": [item for item in workflow if item["state"] != "pending"][:100],
        "independent": _independent_items(db, application_id),
        "kinds": list(APPROVAL_KINDS),
        "policy": (
            "Workflow approvals never authorize external actions. Signing, listing, asset, "
            "compliance, browser, Publishing API, edit commit and reconciliation approvals are "
            "granted only through their own existing endpoints."
        ),
    }


@router.post("/applications/{application_id}/approvals/{approval_id}/decision")
def decide_approval(
    application_id: str,
    approval_id: str,
    payload: ApprovalDecision,
    request: Request,
    db: Session = Depends(get_db),
    user: str = Depends(current_user),
) -> dict:
    row = db.get(OrchestrationApprovalRequest, approval_id)
    if row is None or row.application_id != application_id:
        raise HTTPException(status_code=404, detail="Approval request not found")
    if row.delegated or row.approval_kind not in NON_DELEGATED_KINDS:
        raise HTTPException(
            status_code=409,
            detail=(
                "This approval belongs to its own service boundary and cannot be granted from the "
                f"approval center; use {row.resolution_path or 'the owning workspace'}"
            ),
        )
    if row.state != "pending":
        raise HTTPException(status_code=409, detail="Approval request is not pending")
    if not payload.acknowledge_no_external_authorization:
        raise HTTPException(
            status_code=422,
            detail="Acknowledge that this approval does not authorize any external action",
        )
    if payload.decision == "approve" and payload.fingerprint != row.subject_fingerprint:
        raise HTTPException(status_code=409, detail="Approval must match the current subject fingerprint")
    now = utc_now()
    run = db.get(OrchestrationRun, row.run_id)
    if run.state in TERMINAL_RUN_STATES:
        raise HTTPException(status_code=409, detail="Workflow run is finished")
    row.state = "approved" if payload.decision == "approve" else "rejected"
    row.resolved_at, row.resolved_by = now, user
    if row.approval_kind == "ai_generation_cost":
        from backend.orchestration.steps import cost_fingerprint

        reservation = db.get(OrchestrationCostReservation, row.subject_id)
        if reservation is None or reservation.state not in {"requested", "authorized"}:
            raise HTTPException(status_code=409, detail="Cost reservation is no longer pending")
        if (
            reservation.commit_sha != run.commit_sha
            or cost_fingerprint(reservation) != row.subject_fingerprint
            or (reservation.max_cost_usd or 0) < float(settings.ai_max_generation_cost_usd)
        ):
            raise HTTPException(
                status_code=409,
                detail="Cost authorization scope changed (commit, inputs, model or ceiling); review the new request",
            )
        if payload.decision == "approve":
            reservation.state, reservation.authorized_by, reservation.authorized_at = "authorized", user, now
        else:
            reservation.state = "rejected"
    step = db.get(OrchestrationStep, row.step_id)
    if step and step.state in {"waiting_approval", "waiting_developer_input"}:
        step.next_attempt_at = None
    OrchestrationEngine._event(
        db, row.run_id, row.step_id, "approval_" + row.state,
        f"{row.approval_kind} {row.state} by {user}", approval_id=row.id,
    )
    db.commit()
    _engine(request).advance_run(row.run_id)
    db.refresh(row)
    return _approval_json(row)


# ------------------------------------------------------------------ resources


def _disk(path: str) -> dict:
    target = Path(path).expanduser().resolve()
    probe = target
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    try:
        usage = shutil.disk_usage(probe)
    except OSError:
        return {"path_configured": True, "free_mb": None}
    return {
        "path_configured": True,
        "free_mb": usage.free // (1024 * 1024),
        "total_mb": usage.total // (1024 * 1024),
    }


@router.get("/orchestration/resources")
def resources(db: Session = Depends(get_db), _: str = Depends(current_user)) -> dict:
    from backend.listings import month_key

    month = db.get(AIUsageMonth, month_key())
    reserved = month.reserved_usd if month else 0.0
    spent = month.spent_usd if month else 0.0
    durations = db.execute(
        select(OrchestrationAgentExecution.agent_key, func.avg(OrchestrationAgentExecution.duration_ms), func.count())
        .where(OrchestrationAgentExecution.duration_ms.is_not(None))
        .group_by(OrchestrationAgentExecution.agent_key)
    ).all()
    estimated = db.scalar(select(func.coalesce(func.sum(OrchestrationCostReservation.estimated_usd), 0.0)))
    reported = db.scalar(
        select(func.coalesce(func.sum(OrchestrationCostReservation.reported_usd), 0.0)).where(
            OrchestrationCostReservation.state == "settled"
        )
    )
    return {
        "ai": {
            "mode": settings.ai_mode,
            "month": month_key(),
            "monthly_budget_usd": settings.ai_monthly_budget_usd,
            "reserved_usd": reserved,
            "spent_usd": spent,
            "remaining_usd": round(settings.ai_monthly_budget_usd - reserved - spent, 6),
            "workflow_estimated_usd": estimated,
            "workflow_reported_usd": reported,
            "per_generation_limit_usd": settings.ai_max_generation_cost_usd,
        },
        "builds": {
            "running": db.scalar(select(func.count()).select_from(BuildJob).where(BuildJob.status == "running")),
            "queued": db.scalar(select(func.count()).select_from(BuildJob).where(BuildJob.status == "queued")),
            "orchestration_slots": settings.orchestration_max_concurrent_builds,
            "slots_held": db.scalar(
                select(func.count()).select_from(OrchestrationResourceLock).where(
                    OrchestrationResourceLock.resource_kind == "build_slot",
                    OrchestrationResourceLock.state == "held",
                )
            ),
        },
        "devices": {
            "adb_available": bool(shutil.which("adb")),
            "device_leases": [
                {"device": row.device_serial[:4] + "...", "expires_at": _iso(row.lease_expires_at)}
                for row in db.scalars(select(CaptureDeviceLease))
            ],
            "emulator_note": "Emulator availability is detected by the Creative assets ADB readiness check",
        },
        "browser_sessions": {
            "active": db.scalar(
                select(func.count()).select_from(BrowserSession).where(
                    BrowserSession.state.in_(("queued", "starting", "active", "manual_auth_required"))
                )
            ),
            "limit": settings.orchestration_max_browser_sessions,
            "live_enabled": settings.console_browser_live_enabled,
        },
        "package_locks": [
            {"package_name": row.package_name, "owner_kind": row.owner_kind, "state": row.state}
            for row in db.scalars(select(PlayConsolePackageLease).where(PlayConsolePackageLease.state != "released"))
        ],
        "disk": {
            "orchestration": _disk(settings.orchestration_storage_dir),
            "build_artifacts": _disk(settings.build_artifact_dir),
            "creative_assets": _disk(settings.creative_asset_dir),
            "minimum_free_mb": settings.orchestration_min_free_disk_mb,
        },
        "workflows": {
            "active": db.scalar(
                select(func.count()).select_from(OrchestrationRun).where(
                    OrchestrationRun.state.in_(ORCHESTRATION_ACTIVE_RUN_STATES)
                )
            ),
            "limit": settings.orchestration_max_active_runs,
            "max_concurrent_steps": settings.orchestration_max_concurrent_steps,
            "agent_execution_ms": [
                {"agent": agent_key, "average_ms": int(avg or 0), "executions": count}
                for agent_key, avg, count in durations
            ],
        },
        "host": {"cpu_count": os.cpu_count()},
    }
