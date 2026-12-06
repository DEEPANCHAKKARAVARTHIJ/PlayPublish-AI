"""Persistent, deterministic workflow engine.

Coordination rules:
- Steps run only when every dependency is completed or skipped (optional steps may fail).
- Claims are atomic conditional UPDATEs with a lease generation; results are written only
  if the generation still matches (fencing), so a stale worker can never overwrite state.
- Failed attempts retry with bounded exponential backoff; unknown external outcomes are
  never retried automatically.
- A changed source commit or a stale approval invalidates the affected step and every
  dependent step, their output references and their approval requests.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from backend.database.models import (
    ORCHESTRATION_ACTIVE_RUN_STATES,
    AnalysisJob,
    Application,
    BuildJob,
    CaptureDeviceLease,
    CaptureJob,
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
    utc_now,
)
from backend.orchestration import steps as step_handlers
from backend.orchestration.registry import AGENTS, EXECUTION_MODES
from backend.orchestration.templates import TEMPLATE_VERSION, TEMPLATES
from backend.security.secrets import redact_secrets
from backend.settings import settings

TERMINAL_RUN_STATES = {"completed", "failed", "cancelled"}
SATISFIED_STEP_STATES = {"completed", "skipped"}
POLLED_STEP_STATES = (
    "waiting_external",
    "waiting_approval",
    "waiting_developer_input",
    "unknown_external_outcome",
)
FINAL_STEP_STATES = {"completed", "skipped", "failed", "cancelled"}
JOB_MODELS = {"analysis_job": AnalysisJob, "build_job": BuildJob, "capture_job": CaptureJob}
ACTIVE_JOB_STATES = ("queued", "running")


def _aware(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


def canonical_hash(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()


class OrchestrationEngine:
    def __init__(
        self,
        factory: sessionmaker,
        *,
        worker_id: str | None = None,
        poll_seconds: dict[str, float] | None = None,
    ):
        self.factory = factory
        self.worker_id = worker_id or str(uuid4())
        self.poll_seconds = {
            "waiting_external": 2.0,
            "waiting_approval": 3.0,
            "waiting_developer_input": 5.0,
            "unknown_external_outcome": 10.0,
            **(poll_seconds or {}),
        }

    # ------------------------------------------------------------------ creation

    @staticmethod
    def ensure_definition(db: Session, template_key: str) -> OrchestrationDefinition:
        template = TEMPLATES[template_key]
        fingerprint = template.fingerprint()
        row = db.scalar(
            select(OrchestrationDefinition).where(
                OrchestrationDefinition.template_key == template_key,
                OrchestrationDefinition.version == TEMPLATE_VERSION,
            )
        )
        if row is None:
            row = OrchestrationDefinition(
                template_key=template_key,
                version=TEMPLATE_VERSION,
                name=template.name,
                description=template.description,
                graph=template.graph(),
                fingerprint=fingerprint,
            )
            try:
                with db.begin_nested():
                    db.add(row)
                    db.flush()
            except IntegrityError:
                row = db.scalar(
                    select(OrchestrationDefinition).where(
                        OrchestrationDefinition.template_key == template_key,
                        OrchestrationDefinition.version == TEMPLATE_VERSION,
                    )
                )
        if row.fingerprint != fingerprint:
            raise RuntimeError("Workflow template changed without a version bump")
        return row

    def create_run(
        self,
        db: Session,
        *,
        application_id: str,
        template_key: str,
        execution_mode: str,
        options: dict,
        idempotency_key: str,
        requested_by: str,
    ) -> tuple[OrchestrationRun, bool]:
        if template_key not in TEMPLATES:
            raise HTTPException(status_code=422, detail="Unknown workflow template")
        template = TEMPLATES[template_key]
        if execution_mode not in EXECUTION_MODES or execution_mode not in template.modes:
            raise HTTPException(
                status_code=422, detail="Execution mode is not supported by this workflow"
            )
        application = db.get(Application, application_id)
        if application is None:
            raise HTTPException(status_code=404, detail="Application not found")
        if (execution_mode == "simulated") != bool(application.simulated):
            raise HTTPException(
                status_code=422,
                detail=(
                    "Simulated workflows run only for simulated applications, and simulated "
                    "applications run only simulated workflows"
                ),
            )
        if execution_mode == "simulated" and options.get("gameplay_capture") == "required":
            raise HTTPException(
                status_code=422,
                detail="Gameplay capture needs a real APK and device; it cannot be simulated",
            )
        snapshot = {
            "template_key": template_key,
            "template_version": TEMPLATE_VERSION,
            "execution_mode": execution_mode,
            "options": options,
            "application": {
                "id": application.id,
                "name": application.name,
                "package_name": application.package_name,
                "repository_url": application.repository_url,
                "simulated": bool(application.simulated),
            },
        }
        fingerprint = canonical_hash(snapshot)
        existing = db.scalar(
            select(OrchestrationRun).where(
                OrchestrationRun.application_id == application_id,
                OrchestrationRun.idempotency_key == idempotency_key,
            )
        )
        if existing:
            if existing.input_fingerprint != fingerprint:
                raise HTTPException(
                    status_code=409,
                    detail="Idempotency key was already used for a different workflow request",
                )
            return existing, False
        active = db.scalar(
            select(func.count())
            .select_from(OrchestrationRun)
            .where(OrchestrationRun.state.in_(ORCHESTRATION_ACTIVE_RUN_STATES))
        )
        if active >= settings.orchestration_max_active_runs:
            raise HTTPException(
                status_code=429,
                detail=f"Active workflow limit reached ({settings.orchestration_max_active_runs})",
            )
        definition = self.ensure_definition(db, template_key)
        now = utc_now()
        run = OrchestrationRun(
            application_id=application_id,
            definition_id=definition.id,
            template_key=template_key,
            execution_mode=execution_mode,
            simulated=execution_mode == "simulated",
            state="queued",
            idempotency_key=idempotency_key,
            input_snapshot=snapshot,
            input_fingerprint=fingerprint,
            progress="Queued",
            requested_by=requested_by,
            deadline_at=now + timedelta(seconds=settings.orchestration_run_timeout_seconds),
        )
        db.add(run)
        try:
            db.flush()
        except IntegrityError as exc:
            db.rollback()
            raise HTTPException(
                status_code=409,
                detail="An active run of this workflow already exists for this application",
            ) from exc
        by_key: dict[str, OrchestrationStep] = {}
        for index, key in enumerate(definition.graph["order"]):
            spec = next(item for item in definition.graph["steps"] if item["key"] == key)
            policy = AGENTS[spec["agent"]]
            step = OrchestrationStep(
                run_id=run.id,
                step_key=key,
                agent_key=spec["agent"],
                name=spec["name"],
                order_index=index,
                optional=spec["optional"]
                and not (
                    key == "capture_gameplay" and options.get("gameplay_capture") == "required"
                ),
                state="waiting_dependencies",
                max_attempts=policy.retry.max_attempts,
                timeout_seconds=policy.timeout_seconds,
            )
            db.add(step)
            by_key[key] = step
        db.flush()
        for spec in definition.graph["steps"]:
            for dependency in spec["depends_on"]:
                db.add(
                    OrchestrationStepDependency(
                        run_id=run.id,
                        step_id=by_key[spec["key"]].id,
                        depends_on_step_id=by_key[dependency].id,
                    )
                )
        self._event(db, run.id, None, "run_created", f"{template.name} queued in {execution_mode} mode")
        try:
            db.commit()
        except IntegrityError as exc:
            db.rollback()
            raise HTTPException(
                status_code=409,
                detail="An active run of this workflow already exists for this application",
            ) from exc
        return run, True

    # ------------------------------------------------------------------ helpers

    @staticmethod
    def _event(db: Session, run_id: str, step_id: str | None, kind: str, message: str, **details) -> None:
        db.add(
            OrchestrationEvent(
                run_id=run_id,
                step_id=step_id,
                event_type=kind,
                message=redact_secrets(message, limit=500),
                details=details,
            )
        )

    @staticmethod
    def _graph(db: Session, run_id: str) -> tuple[dict[str, OrchestrationStep], dict[str, set[str]]]:
        rows = list(
            db.scalars(
                select(OrchestrationStep)
                .where(OrchestrationStep.run_id == run_id)
                .order_by(OrchestrationStep.order_index)
            )
        )
        by_id = {row.id: row for row in rows}
        deps: dict[str, set[str]] = {row.id: set() for row in rows}
        for edge in db.scalars(
            select(OrchestrationStepDependency).where(OrchestrationStepDependency.run_id == run_id)
        ):
            deps[edge.step_id].add(edge.depends_on_step_id)
        return by_id, deps

    @staticmethod
    def _descendants(deps: dict[str, set[str]], root: str) -> set[str]:
        children: dict[str, set[str]] = {}
        for child, parents in deps.items():
            for parent in parents:
                children.setdefault(parent, set()).add(child)
        seen: set[str] = set()
        stack = [root]
        while stack:
            for child in children.get(stack.pop(), ()):
                if child not in seen:
                    seen.add(child)
                    stack.append(child)
        return seen

    @staticmethod
    def _ancestors(deps: dict[str, set[str]], root: str) -> set[str]:
        seen: set[str] = set()
        stack = [root]
        while stack:
            for parent in deps.get(stack.pop(), ()):
                if parent not in seen:
                    seen.add(parent)
                    stack.append(parent)
        return seen

    @staticmethod
    def _dependency_satisfied(step: OrchestrationStep) -> bool:
        return step.state in SATISFIED_STEP_STATES or (step.optional and step.state == "failed")

    # ------------------------------------------------------------------ invalidation

    def invalidate(
        self, db: Session, run: OrchestrationRun, step_id: str, reason: str, *, include_self: bool
    ) -> list[str]:
        by_id, deps = self._graph(db, run.id)
        targets = self._descendants(deps, step_id)
        if include_self:
            targets.add(step_id)
        now = utc_now()
        affected = []
        for target_id in sorted(targets, key=lambda item: by_id[item].order_index):
            step = by_id[target_id]
            if step.state in {"waiting_dependencies", "cancelled"} and not step.output_summary:
                continue
            if step.state == "unknown_external_outcome":
                # Never discard an unresolved external outcome; it still needs reconciliation.
                continue
            job_active = self._job_active(db, step.external_kind, step.external_id)
            if step.external_id:
                self._record_job_ref(db, run, step, step.external_kind, step.external_id)
                if job_active:
                    # The old job belongs to stale inputs: ask it to stop, and keep its
                    # resource slot until it reaches a terminal state or the slot expires.
                    self._propagate_cancel(db, step)
                    job_active = self._job_active(db, step.external_kind, step.external_id)
            step.state = "waiting_dependencies"
            step.invalidated_at, step.invalidation_reason = now, reason[:300]
            step.output_summary, step.output_fingerprint = None, None
            step.waiting_reason, step.missing_inputs = None, None
            step.external_kind, step.external_id = None, None
            step.error_code, step.error_message = None, None
            step.next_attempt_at, step.completed_at = None, None
            step.worker_id, step.lease_expires_at = None, None
            step.lease_generation += 1
            step.max_attempts = step.attempt_count + AGENTS[step.agent_key].retry.max_attempts
            if job_active:
                self._drain_slots(db, step.id)
            else:
                step_handlers.release_slots(db, step.id)
            db.execute(
                update(OrchestrationArtifactRef)
                .where(
                    OrchestrationArtifactRef.step_id == step.id,
                    OrchestrationArtifactRef.valid.is_(True),
                )
                .values(valid=False, invalidation_reason=reason[:300])
            )
            db.execute(
                update(OrchestrationCostReservation)
                .where(
                    OrchestrationCostReservation.step_id == step.id,
                    OrchestrationCostReservation.state.in_(("requested", "authorized")),
                )
                .values(state="released")
            )
            db.execute(
                update(OrchestrationApprovalRequest)
                .where(
                    OrchestrationApprovalRequest.step_id == step.id,
                    OrchestrationApprovalRequest.state.in_(("pending", "approved", "satisfied")),
                )
                .values(state="stale", resolved_at=now)
            )
            affected.append(step.step_key)
        if affected:
            self._event(
                db,
                run.id,
                step_id,
                "outputs_invalidated",
                f"{reason}; invalidated {', '.join(affected)}",
                steps=affected,
            )
        return affected

    def _revalidate(self, db: Session, run: OrchestrationRun) -> bool:
        changed = False
        by_id, deps = self._graph(db, run.id)
        application = db.get(Application, run.application_id)
        for step in sorted(by_id.values(), key=lambda item: item.order_index):
            validator = step_handlers.REVALIDATORS.get(step.step_key)
            if validator is None or step.state != "completed":
                continue
            ctx = self._context(db, run, step, application, by_id, deps)
            reason = validator(ctx)
            if reason:
                self.invalidate(db, run, step.id, reason, include_self=True)
                changed = True
                by_id, deps = self._graph(db, run.id)
        return changed

    # ------------------------------------------------------------------ run advance

    def _context(self, db, run, step, application, by_id, deps) -> step_handlers.StepContext:
        ancestor_ids = self._ancestors(deps, step.id)
        inputs: dict[str, list[OrchestrationArtifactRef]] = {}
        if ancestor_ids:
            for ref in db.scalars(
                select(OrchestrationArtifactRef).where(
                    OrchestrationArtifactRef.step_id.in_(ancestor_ids),
                    OrchestrationArtifactRef.direction == "output",
                    OrchestrationArtifactRef.valid.is_(True),
                )
            ):
                inputs.setdefault(by_id[ref.step_id].step_key, []).append(ref)
        return step_handlers.StepContext(db, run, step, application, inputs)

    def advance_run(self, run_id: str) -> None:
        with self.factory() as db:
            run = db.get(OrchestrationRun, run_id)
            if run is None or run.state in TERMINAL_RUN_STATES:
                return
            now = utc_now()
            if not run.cancel_requested and _aware(run.deadline_at) <= now:
                run.cancel_requested, run.error_code = True, "run_deadline_exceeded"
            if run.cancel_requested:
                deadline = run.error_code == "run_deadline_exceeded"
                self._cancel(
                    db,
                    run,
                    "Workflow deadline exceeded" if deadline else "Cancelled by developer",
                    final_state="failed" if deadline else "cancelled",
                )
                db.commit()
                return
            if run.started_at is None:
                run.started_at = now
            self._revalidate(db, run)
            by_id, deps = self._graph(db, run.id)
            for step in sorted(by_id.values(), key=lambda item: item.order_index):
                parents = [by_id[item] for item in deps[step.id]]
                if step.state in {"waiting_dependencies", "blocked"}:
                    if all(self._dependency_satisfied(parent) for parent in parents):
                        db.execute(
                            update(OrchestrationStep)
                            .where(
                                OrchestrationStep.id == step.id,
                                OrchestrationStep.state == step.state,
                            )
                            .values(state="queued", waiting_reason=None, next_attempt_at=None)
                        )
                        self._event(db, run.id, step.id, "step_ready", f"{step.name} ready")
                    elif any(
                        parent.state in {"failed", "cancelled", "blocked"}
                        and not (parent.optional and parent.state == "failed")
                        for parent in parents
                    ):
                        failed = next(
                            parent.name
                            for parent in parents
                            if parent.state in {"failed", "cancelled", "blocked"}
                        )
                        if step.state != "blocked":
                            step.state = "blocked"
                            step.waiting_reason = f"Upstream step '{failed}' did not complete"
                    elif step.state == "blocked":
                        step.state, step.waiting_reason = "waiting_dependencies", None
            db.flush()
            self._aggregate(db, run)
            db.commit()

    def _aggregate(self, db: Session, run: OrchestrationRun) -> None:
        by_id, _deps = self._graph(db, run.id)
        steps = list(by_id.values())
        states = {step.state for step in steps}
        required_failed = any(step.state == "failed" and not step.optional for step in steps)
        active = states & {"queued", "running", "waiting_external"}
        if all(self._dependency_satisfied(step) for step in steps):
            state = "completed"
        elif "unknown_external_outcome" in states:
            state = "unknown_external_outcome"
        elif active:
            state = "running"
        elif required_failed:
            state = "failed"
        elif "waiting_approval" in states:
            state = "waiting_approval"
        elif "waiting_developer_input" in states:
            state = "waiting_developer_input"
        elif "blocked" in states:
            state = "blocked"
        else:
            state = "waiting_dependencies"
        completed = sum(1 for step in steps if self._dependency_satisfied(step))
        if state != run.state:
            self._event(db, run.id, None, "run_state", f"Run is now {state}", state=state)
        run.state = state
        run.progress = f"{completed} of {len(steps)} steps complete"
        run.readiness = self.readiness(db, run, by_id)
        if state in TERMINAL_RUN_STATES:
            run.completed_at = run.completed_at or utc_now()
        else:
            run.completed_at = None

    def readiness(self, db: Session, run: OrchestrationRun, by_id: dict | None = None) -> dict:
        if by_id is None:
            by_id, _ = self._graph(db, run.id)
        steps = list(by_id.values())
        pending = db.scalar(
            select(func.count())
            .select_from(OrchestrationApprovalRequest)
            .where(
                OrchestrationApprovalRequest.run_id == run.id,
                OrchestrationApprovalRequest.state == "pending",
            )
        )
        missing = [
            {"step": step.step_key, "inputs": step.missing_inputs or [step.waiting_reason]}
            for step in steps
            if step.state in {"waiting_developer_input", "waiting_approval", "blocked"}
        ]
        manifest = db.scalar(
            select(OrchestrationArtifactRef).where(
                OrchestrationArtifactRef.run_id == run.id,
                OrchestrationArtifactRef.ref_kind.in_(("release_manifest", "simulated_release_manifest")),
                OrchestrationArtifactRef.valid.is_(True),
            )
        )
        complete = all(self._dependency_satisfied(step) for step in steps)
        return {
            "complete": complete,
            "simulated": run.simulated,
            "ready_for_release_review": complete and not run.simulated,
            "live_eligible": False if run.simulated else None,
            "live_eligibility_note": (
                "Simulated runs can never qualify for live publishing"
                if run.simulated
                else "Live eligibility is decided only by the Publishing workspace's own gates"
            ),
            "pending_approvals": pending,
            "missing_inputs": missing,
            "manifest_fingerprint": manifest.sha256 if manifest else None,
            "auto_publish": False,
        }

    # ------------------------------------------------------------------ cancellation

    def _cancel(
        self, db: Session, run: OrchestrationRun, reason: str, *, final_state: str = "cancelled"
    ) -> None:
        """Cancel every step; steps with live service jobs wait until those jobs stop."""
        now = utc_now()
        waiting = 0
        for step in db.scalars(select(OrchestrationStep).where(OrchestrationStep.run_id == run.id)):
            if step.state in FINAL_STEP_STATES or step.state == "unknown_external_outcome":
                continue
            self._propagate_cancel(db, step)
            if self._job_active(db, step.external_kind, step.external_id):
                if step.state != "cancelling":
                    step.state = "cancelling"
                    step.waiting_reason = "Waiting for the underlying job to stop before releasing resources"
                    step.worker_id, step.lease_expires_at = None, None
                    step.lease_generation += 1
                    step_handlers.release_slots(db, step.id, "step_slot")
                    self._event(db, run.id, step.id, "step_cancelling", f"{step.name}: stopping underlying job")
                waiting += 1
                continue
            if step.external_id:
                self._record_job_ref(db, run, step, step.external_kind, step.external_id)
            step.state, step.waiting_reason = "cancelled", reason[:500]
            step.worker_id, step.lease_expires_at = None, None
            step.lease_generation += 1
            step_handlers.release_slots(db, step.id)
        db.execute(
            update(OrchestrationApprovalRequest)
            .where(
                OrchestrationApprovalRequest.run_id == run.id,
                OrchestrationApprovalRequest.state == "pending",
            )
            .values(state="cancelled", resolved_at=now)
        )
        db.execute(
            update(OrchestrationCostReservation)
            .where(
                OrchestrationCostReservation.run_id == run.id,
                OrchestrationCostReservation.state.in_(("requested", "authorized")),
            )
            .values(state="released")
        )
        if waiting:
            run.progress = f"Cancelling: waiting for {waiting} underlying job(s) to stop"
            return
        run.state, run.completed_at, run.progress = final_state, now, reason
        self._event(db, run.id, None, "run_cancelled", reason)

    @staticmethod
    def _job_active(db: Session, kind: str | None, job_id: str | None) -> bool:
        model = JOB_MODELS.get(kind or "")
        row = db.get(model, job_id) if model is not None and job_id else None
        if row is not None:
            db.refresh(row)
        return bool(row and row.status in ACTIVE_JOB_STATES)

    @staticmethod
    def _record_job_ref(db: Session, run: OrchestrationRun, step: OrchestrationStep, kind: str, job_id: str) -> None:
        """Keep a permanent reference to every underlying service job a step used."""
        exists = db.scalar(
            select(OrchestrationArtifactRef.id).where(
                OrchestrationArtifactRef.step_id == step.id,
                OrchestrationArtifactRef.direction == "job",
                OrchestrationArtifactRef.ref_id == job_id,
            )
        )
        if exists:
            return
        model = JOB_MODELS.get(kind)
        row = db.get(model, job_id) if model is not None else None
        db.add(
            OrchestrationArtifactRef(
                run_id=run.id,
                step_id=step.id,
                application_id=run.application_id,
                direction="job",
                ref_kind=kind,
                ref_id=job_id,
                commit_sha=getattr(row, "commit_sha", None) or getattr(row, "source_commit_sha", None),
                simulated=run.simulated,
                details={"status_at_record": getattr(row, "status", None)},
            )
        )

    @staticmethod
    def _drain_slots(db: Session, step_id: str) -> None:
        """Keep resource slots held by a step whose job is still stopping, with a safety expiry."""
        expiry = utc_now() + timedelta(seconds=settings.build_timeout_seconds + 300)
        for row in db.scalars(
            select(OrchestrationResourceLock).where(
                OrchestrationResourceLock.owner_step_id == step_id,
                OrchestrationResourceLock.resource_kind != "step_slot",
            )
        ):
            row.expires_at = expiry
        step_handlers.release_slots(db, step_id, "step_slot")

    @staticmethod
    def _propagate_cancel(db: Session, step: OrchestrationStep) -> None:
        if step.external_kind == "analysis_job" and step.external_id:
            db.execute(
                update(AnalysisJob)
                .where(AnalysisJob.id == step.external_id, AnalysisJob.status.in_(("queued", "running")))
                .values(cancel_requested=True)
            )
            db.execute(
                update(AnalysisJob)
                .where(AnalysisJob.id == step.external_id, AnalysisJob.status == "queued")
                .values(status="cancelled", progress="Cancelled by workflow")
            )
        if step.external_kind == "build_job" and step.external_id:
            db.execute(
                update(BuildJob)
                .where(BuildJob.id == step.external_id, BuildJob.status.in_(("queued", "running")))
                .values(cancel_requested=True)
            )
            db.execute(
                update(BuildJob)
                .where(BuildJob.id == step.external_id, BuildJob.status == "queued")
                .values(status="cancelled", progress="Cancelled by workflow")
            )
        if step.external_kind == "capture_job" and step.external_id:
            db.execute(
                update(CaptureJob)
                .where(CaptureJob.id == step.external_id, CaptureJob.status == "running")
                .values(cancel_requested=True)
            )
            cancelled = db.execute(
                update(CaptureJob)
                .where(CaptureJob.id == step.external_id, CaptureJob.status == "queued")
                .values(status="cancelled", error_code="cancelled_by_workflow")
            ).rowcount
            if cancelled:
                for lease in db.scalars(
                    select(CaptureDeviceLease).where(CaptureDeviceLease.capture_job_id == step.external_id)
                ):
                    db.delete(lease)

    # ------------------------------------------------------------------ recovery

    def recover_expired_leases(self) -> int:
        now = utc_now()
        recovered = 0
        with self.factory() as db:
            candidates = list(
                db.scalars(
                    select(OrchestrationStep).where(
                        OrchestrationStep.state == "running",
                        OrchestrationStep.lease_expires_at < now,
                    )
                )
            )
            for step in candidates:
                spec = AGENTS[step.agent_key]
                if spec.external_mutation:
                    values, outcome = {"state": "unknown_external_outcome", "error_code": "worker_lost_during_external_mutation"}, "unknown"
                elif step.attempt_count < step.max_attempts:
                    values = {
                        "state": "queued",
                        "next_attempt_at": now + timedelta(seconds=spec.retry.delay(step.attempt_count)),
                    }
                    outcome = "lease_expired_retry_scheduled"
                else:
                    values, outcome = {"state": "failed", "error_code": "worker_lease_expired"}, "lease_expired"
                # Conditional on the exact lease generation: a worker that is concurrently
                # recording its result (and holds the row) wins, and this recovery is skipped.
                changed = db.execute(
                    update(OrchestrationStep)
                    .where(
                        OrchestrationStep.id == step.id,
                        OrchestrationStep.state == "running",
                        OrchestrationStep.lease_generation == step.lease_generation,
                        OrchestrationStep.lease_expires_at < now,
                    )
                    .values(
                        lease_generation=step.lease_generation + 1,
                        worker_id=None,
                        lease_expires_at=None,
                        updated_at=now,
                        **values,
                    )
                    .execution_options(synchronize_session=False)
                ).rowcount
                if changed != 1:
                    continue
                step_handlers.release_slots(db, step.id, "step_slot")
                execution = db.scalar(
                    select(OrchestrationAgentExecution).where(
                        OrchestrationAgentExecution.step_id == step.id,
                        OrchestrationAgentExecution.attempt_number == step.attempt_count,
                    )
                )
                if execution and execution.finished_at is None:
                    execution.outcome, execution.finished_at = outcome, now
                    execution.error_code = "worker_lease_expired"
                self._event(
                    db, step.run_id, step.id, "lease_recovered",
                    f"{step.name}: worker lease expired ({outcome})",
                )
                recovered += 1
            db.commit()
        return recovered

    # ------------------------------------------------------------------ execution

    def _claimable(self, db: Session) -> list[OrchestrationStep]:
        now = utc_now()
        running = db.scalar(
            select(func.count()).select_from(OrchestrationStep).where(OrchestrationStep.state == "running")
        )
        if running >= settings.orchestration_max_concurrent_steps:
            return []
        candidates = db.scalars(
            select(OrchestrationStep)
            .join(OrchestrationRun, OrchestrationRun.id == OrchestrationStep.run_id)
            .where(
                OrchestrationRun.state.in_(ORCHESTRATION_ACTIVE_RUN_STATES),
                OrchestrationRun.cancel_requested.is_(False),
                OrchestrationStep.state.in_(("queued", *POLLED_STEP_STATES)),
            )
            .order_by(OrchestrationRun.created_at, OrchestrationStep.order_index)
        )
        due_steps = [
            step
            for step in candidates
            if _aware(step.next_attempt_at) is None or _aware(step.next_attempt_at) <= now
        ]
        # Fresh work first, then the longest-waiting poll, so polls rotate fairly and
        # never starve queued steps.
        floor = datetime.min.replace(tzinfo=UTC)
        due_steps.sort(
            key=lambda step: (step.state != "queued", _aware(step.next_attempt_at) or floor)
        )
        return due_steps

    def _claim(self, step: OrchestrationStep) -> tuple[int, bool] | None:
        now = utc_now()
        new_attempt = step.state == "queued"
        generation = step.lease_generation + 1
        lease = timedelta(seconds=settings.orchestration_step_lease_seconds)
        with self.factory() as db:
            # Concurrency limit: one atomic slot row per allowed concurrent step.
            slot = step_handlers.acquire_slot(
                db, "step_slot", settings.orchestration_max_concurrent_steps, step.run_id, step.id
            )
            if slot is None:
                db.rollback()
                return None
            changed = db.execute(
                update(OrchestrationStep)
                .where(
                    OrchestrationStep.id == step.id,
                    OrchestrationStep.state == step.state,
                    OrchestrationStep.lease_generation == step.lease_generation,
                )
                .values(
                    state="running",
                    worker_id=self.worker_id,
                    lease_generation=generation,
                    lease_expires_at=now + lease,
                    heartbeat_at=now,
                    attempt_count=OrchestrationStep.attempt_count + (1 if new_attempt else 0),
                    started_at=func.coalesce(OrchestrationStep.started_at, now),
                    updated_at=now,
                )
            ).rowcount
            if changed != 1:
                db.rollback()
                return None
            row = db.get(OrchestrationStep, step.id)
            db.refresh(row)
            if new_attempt:
                db.add(
                    OrchestrationAgentExecution(
                        run_id=row.run_id,
                        step_id=row.id,
                        agent_key=row.agent_key,
                        attempt_number=row.attempt_count,
                        worker_id=self.worker_id,
                        lease_generation=generation,
                        simulated=db.get(OrchestrationRun, row.run_id).simulated,
                    )
                )
                self._event(
                    db, row.run_id, row.id, "step_started",
                    f"{row.name} attempt {row.attempt_count} started",
                    worker_id=self.worker_id,
                )
            try:
                db.commit()
            except IntegrityError:
                # Another worker already recorded this attempt: never execute twice.
                db.rollback()
                return None
        return generation, new_attempt

    def _heartbeat(self, step_id: str, generation: int, stop: threading.Event) -> None:
        interval = max(settings.orchestration_step_lease_seconds / 3, 1)
        while not stop.wait(interval):
            try:
                changed = self._beat(step_id, generation)
            except Exception:  # noqa: BLE001, S112 - a missed beat is retried; the lease bounds staleness
                continue
            if changed != 1:
                return

    def _beat(self, step_id: str, generation: int) -> int:
        with self.factory() as db:
            changed = db.execute(
                update(OrchestrationStep)
                .where(
                    OrchestrationStep.id == step_id,
                    OrchestrationStep.lease_generation == generation,
                    OrchestrationStep.worker_id == self.worker_id,
                    OrchestrationStep.state == "running",
                )
                .values(
                    heartbeat_at=utc_now(),
                    lease_expires_at=utc_now()
                    + timedelta(seconds=settings.orchestration_step_lease_seconds),
                )
            ).rowcount
            db.commit()
            return changed

    def execute_next(self) -> bool:
        with self.factory() as db:
            candidates = self._claimable(db)
            for item in candidates:
                db.expunge(item)
        if not candidates:
            return False
        claim = None
        for step in candidates:
            # Concurrent executors race for the same first candidate; the loser moves on
            # to the next ready step instead of idling, so independent steps run in parallel.
            previous_state = step.state
            claim = self._claim(step)
            if claim is not None:
                break
        if claim is None:
            return True
        generation, _new_attempt = claim
        stop = threading.Event()
        beat = threading.Thread(
            target=self._heartbeat, args=(step.id, generation, stop), daemon=True
        )
        beat.start()
        started = time.monotonic()
        try:
            with self.factory() as db:
                row = db.get(OrchestrationStep, step.id)
                run = db.get(OrchestrationRun, row.run_id)
                application = db.get(Application, run.application_id)
                by_id, deps = self._graph(db, run.id)
                ctx = self._context(db, run, row, application, by_id, deps)
                handler = step_handlers.HANDLERS[row.step_key]
                try:
                    outcome = handler(ctx)
                except HTTPException as exc:
                    db.rollback()
                    outcome = step_handlers.from_http_error(exc, row.name)
                except Exception as exc:  # noqa: BLE001 - details may contain secrets; store the type only
                    db.rollback()
                    outcome = step_handlers.StepOutcome(
                        "failed",
                        error_code="transient_failure",
                        error_message=f"{row.name} raised {type(exc).__name__}",
                        retryable=True,
                    )
                input_refs = [
                    (ref.ref_kind, ref.ref_id, ref.sha256)
                    for parent in deps[row.id]
                    for ref in ctx.refs(by_id[parent].step_key)
                ]
        finally:
            stop.set()
        self._record(step.id, generation, outcome, input_refs, int((time.monotonic() - started) * 1000))
        # A poll that leaves the step in the same waiting state is not progress.
        return previous_state == "queued" or outcome.status != previous_state

    def _record(
        self,
        step_id: str,
        generation: int,
        outcome: step_handlers.StepOutcome,
        input_refs: list[tuple],
        duration_ms: int,
    ) -> None:
        now = utc_now()
        with self.factory() as db:
            # Seal: a conditional UPDATE on the exact lease takes the row for this transaction,
            # so recovery or invalidation can never interleave with writing this result.
            sealed = db.execute(
                update(OrchestrationStep)
                .where(
                    OrchestrationStep.id == step_id,
                    OrchestrationStep.lease_generation == generation,
                    OrchestrationStep.worker_id == self.worker_id,
                    OrchestrationStep.state == "running",
                )
                .values(updated_at=now)
                .execution_options(synchronize_session=False)
            ).rowcount
            step = db.get(OrchestrationStep, step_id)
            if step is not None:
                db.refresh(step)
            if sealed != 1 or step is None:
                step_handlers.release_slots(db, step_id, "step_slot")
                if step is not None:
                    self._event(
                        db, step.run_id, step.id, "stale_result_discarded",
                        f"{step.name}: result from a superseded lease was discarded",
                    )
                    db.commit()
                return
            run = db.get(OrchestrationRun, step.run_id)
            spec = AGENTS[step.agent_key]
            execution = db.scalar(
                select(OrchestrationAgentExecution).where(
                    OrchestrationAgentExecution.step_id == step.id,
                    OrchestrationAgentExecution.attempt_number == step.attempt_count,
                )
            )
            self._record_approvals(db, run, step, outcome)
            status = outcome.status
            step.worker_id, step.lease_expires_at = None, None
            step.waiting_reason = outcome.waiting_reason
            step.missing_inputs = outcome.missing_inputs or None
            if outcome.external:
                if (step.external_kind, step.external_id) != tuple(outcome.external):
                    self._record_job_ref(db, run, step, *outcome.external)
                step.external_kind, step.external_id = outcome.external
            if outcome.release_resources or status in {"completed", "skipped", "failed"}:
                step_handlers.release_slots(db, step.id)
            else:
                step_handlers.release_slots(db, step.id, "step_slot")
            execution_outcome = None
            if status in {"completed", "skipped"}:
                db.execute(
                    update(OrchestrationArtifactRef)
                    .where(
                        OrchestrationArtifactRef.step_id == step.id,
                        OrchestrationArtifactRef.valid.is_(True),
                        OrchestrationArtifactRef.direction != "job",
                    )
                    .values(valid=False, invalidation_reason="Superseded by a newer step result")
                )
                for kind, ref_id, sha in input_refs:
                    db.add(
                        OrchestrationArtifactRef(
                            run_id=run.id, step_id=step.id, application_id=run.application_id,
                            direction="input", ref_kind=kind, ref_id=ref_id, sha256=sha,
                            commit_sha=run.commit_sha, simulated=run.simulated, details={},
                        )
                    )
                for ref in outcome.outputs:
                    db.add(
                        OrchestrationArtifactRef(
                            run_id=run.id, step_id=step.id, application_id=run.application_id,
                            direction="output", ref_kind=ref.kind, ref_id=ref.ref_id,
                            sha256=ref.sha256, commit_sha=ref.commit_sha,
                            simulated=ref.simulated or run.simulated, details=ref.details,
                        )
                    )
                step.state, step.completed_at = status, now
                step.output_summary = outcome.summary
                step.output_fingerprint = canonical_hash(
                    [(ref.kind, ref.ref_id, ref.sha256) for ref in outcome.outputs]
                )
                step.error_code, step.error_message = None, None
                step.next_attempt_at = None
                execution_outcome = status
                self._event(db, run.id, step.id, "step_" + status, f"{step.name} {status}")
                if step.step_key == "resolve_commit":
                    self._bind_commit(db, run, step, outcome)
            elif status in POLLED_STEP_STATES:
                step.state = status
                step.output_summary = outcome.summary or step.output_summary
                step.next_attempt_at = now + timedelta(seconds=self.poll_seconds.get(status, 5.0))
                if status == "unknown_external_outcome":
                    step.error_code = outcome.error_code or "external_outcome_unknown"
                    execution_outcome = "unknown"
                self._event(
                    db, run.id, step.id, "step_" + status,
                    f"{step.name}: {outcome.waiting_reason or status}",
                )
            else:  # failed
                step.error_code = (outcome.error_code or "failed")[:64]
                step.error_message = redact_secrets(outcome.error_message or "", limit=500) or None
                if outcome.retryable and step.attempt_count < step.max_attempts:
                    delay = spec.retry.delay(step.attempt_count)
                    step.state = "queued"
                    step.next_attempt_at = now + timedelta(seconds=delay)
                    execution_outcome = "retry_scheduled"
                    if step.external_kind and step.external_id:
                        # A retry starts a fresh service job; the terminal one stays recorded.
                        self._record_job_ref(db, run, step, step.external_kind, step.external_id)
                        step.external_kind = step.external_id = None
                    if execution:
                        execution.retry_at = step.next_attempt_at
                    self._event(
                        db, run.id, step.id, "step_retry_scheduled",
                        f"{step.name} failed ({step.error_code}); retry in {delay}s",
                    )
                else:
                    step.state = "failed"
                    execution_outcome = "failed"
                    self._event(
                        db, run.id, step.id, "step_failed", f"{step.name} failed ({step.error_code})"
                    )
            if execution and execution_outcome and execution.finished_at is None:
                execution.outcome = execution_outcome
                execution.finished_at = now
                execution.duration_ms = duration_ms
                execution.error_code = step.error_code if execution_outcome != status else None
                execution.error_message = step.error_message if execution_outcome in {"failed", "retry_scheduled"} else None
            sequence = (
                db.scalar(
                    select(func.max(OrchestrationCheckpoint.sequence)).where(
                        OrchestrationCheckpoint.step_id == step.id
                    )
                )
                or 0
            ) + 1
            snapshot = {
                "status": status,
                "attempt": step.attempt_count,
                "external": list(outcome.external) if outcome.external else None,
                "outputs": [(ref.kind, ref.ref_id, ref.sha256) for ref in outcome.outputs],
                "inputs": input_refs,
            }
            db.add(
                OrchestrationCheckpoint(
                    run_id=run.id,
                    step_id=step.id,
                    sequence=sequence,
                    label=status,
                    state_snapshot=snapshot,
                    fingerprint=canonical_hash(snapshot),
                )
            )
            db.commit()

    def _bind_commit(
        self, db: Session, run: OrchestrationRun, step: OrchestrationStep, outcome
    ) -> None:
        new_sha = outcome.summary.get("commit_sha")
        if run.commit_sha and new_sha and new_sha != run.commit_sha:
            old = run.commit_sha
            run.commit_sha = new_sha
            self.invalidate(
                db, run, step.id, f"Source commit changed from {old[:12]} to {new_sha[:12]}",
                include_self=False,
            )
        elif new_sha:
            run.commit_sha = new_sha

    def _record_approvals(self, db: Session, run, step, outcome) -> None:
        now = utc_now()
        listed = set()
        for need in outcome.approvals:
            listed.add((need.kind, need.subject_id))
            row = db.scalar(
                select(OrchestrationApprovalRequest).where(
                    OrchestrationApprovalRequest.step_id == step.id,
                    OrchestrationApprovalRequest.approval_kind == need.kind,
                    OrchestrationApprovalRequest.subject_id == need.subject_id,
                )
            )
            if row is None:
                row = OrchestrationApprovalRequest(
                    run_id=run.id,
                    step_id=step.id,
                    application_id=run.application_id,
                    approval_kind=need.kind,
                    subject_kind=need.subject_kind,
                    subject_id=need.subject_id,
                    summary=need.summary[:500],
                    delegated=need.delegated,
                    details={},
                )
                db.add(row)
            subject_changed = bool(
                row.subject_fingerprint
                and need.fingerprint
                and row.subject_fingerprint != need.fingerprint
            )
            if subject_changed and row.state in {"approved", "satisfied"}:
                # The subject changed: any earlier decision no longer applies.
                row.state = "stale"
            row.subject_fingerprint = need.fingerprint
            row.summary = need.summary[:500]
            row.resolution_path = need.resolution_path
            row.details = {**need.details, "blocking": need.blocking}
            if need.satisfied:
                if row.state != "approved":
                    row.state, row.resolved_at = "satisfied", row.resolved_at or now
            elif row.state in {"satisfied", "stale", "superseded", "cancelled"} or (
                row.state == "approved" and not need.delegated
            ):
                row.state, row.resolved_at, row.resolved_by = "pending", None, None
        for row in db.scalars(
            select(OrchestrationApprovalRequest).where(
                OrchestrationApprovalRequest.step_id == step.id,
                OrchestrationApprovalRequest.state == "pending",
            )
        ):
            if (row.approval_kind, row.subject_id) not in listed:
                row.state, row.resolved_at = "superseded", now

    # ------------------------------------------------------------------ loop

    def process_once(self, *, coordinate: bool = True) -> bool:
        progressed = False
        if coordinate:
            progressed = self.recover_expired_leases() > 0
            with self.factory() as db:
                run_ids = list(
                    db.scalars(
                        select(OrchestrationRun.id)
                        .where(OrchestrationRun.state.in_(ORCHESTRATION_ACTIVE_RUN_STATES))
                        .order_by(OrchestrationRun.created_at)
                    )
                )
            for run_id in run_ids:
                self.advance_run(run_id)
        executed = self.execute_next()
        if executed and coordinate:
            with self.factory() as db:
                run_ids = list(
                    db.scalars(
                        select(OrchestrationRun.id).where(
                            OrchestrationRun.state.in_(ORCHESTRATION_ACTIVE_RUN_STATES)
                        )
                    )
                )
            for run_id in run_ids:
                self.advance_run(run_id)
        return progressed or executed

    def run_until_idle(self, max_iterations: int = 500) -> int:
        """Process until a full sweep over every due step makes no progress (tests/CLI)."""
        iterations, stalls = 0, 0
        while iterations < max_iterations:
            iterations += 1
            if self.process_once():
                stalls = 0
                continue
            with self.factory() as db:
                pollable = db.scalar(
                    select(func.count())
                    .select_from(OrchestrationStep)
                    .join(OrchestrationRun, OrchestrationRun.id == OrchestrationStep.run_id)
                    .where(
                        OrchestrationRun.state.in_(ORCHESTRATION_ACTIVE_RUN_STATES),
                        OrchestrationStep.state.in_(("queued", *POLLED_STEP_STATES)),
                    )
                )
            stalls += 1
            if stalls > pollable:
                break
        return iterations


class OrchestrationWorker:
    """Background threads: one coordinator plus additional executors for parallel steps."""

    def __init__(self, factory: sessionmaker, *, executors: int | None = None):
        self.factory = factory
        self.count = max(1, min(executors or settings.orchestration_max_concurrent_steps, 4))
        self.engines = [OrchestrationEngine(factory) for _ in range(self.count)]
        self.stopped = threading.Event()
        self.threads: list[threading.Thread] = []

    def start(self) -> None:
        self.engines[0].recover_expired_leases()
        for index, engine in enumerate(self.engines):
            thread = threading.Thread(
                target=self._run,
                args=(engine, index == 0),
                name=f"playpublish-orchestrator-{index}",
                daemon=True,
            )
            self.threads.append(thread)
            thread.start()

    def _run(self, engine: OrchestrationEngine, coordinate: bool) -> None:
        while not self.stopped.is_set():
            try:
                if not engine.process_once(coordinate=coordinate):
                    self.stopped.wait(0.5)
            except Exception:  # noqa: BLE001 - keep orchestration alive across transient DB errors
                self.stopped.wait(1)

    def stop(self) -> None:
        self.stopped.set()
        for thread in self.threads:
            thread.join(timeout=3)
