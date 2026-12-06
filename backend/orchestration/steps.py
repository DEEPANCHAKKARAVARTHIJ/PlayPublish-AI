"""Step handlers.

Every handler delegates to an existing persistent service, is idempotent (safe to run
again after a crash or a poll), and reports one of a small set of outcomes. Handlers
never perform Google Play or Console mutations and never satisfy an approval that
belongs to another service's independent boundary.
"""

from __future__ import annotations

import hashlib
import json
import shutil
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from fastapi import HTTPException
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from backend.analyzer.android import ANALYZER_VERSION, analyze_android
from backend.database.models import (
    AIUsageMonth,
    AIUsageRecord,
    AnalysisJob,
    AnalysisReport,
    Application,
    AssetApproval,
    AssetValidationFinding,
    AssetVersion,
    BrowserJob,
    BuildArtifact,
    BuildJob,
    ComplianceApproval,
    ComplianceReport,
    GooglePlayConnection,
    OrchestrationApprovalRequest,
    OrchestrationArtifactRef,
    OrchestrationCostReservation,
    OrchestrationResourceLock,
    OrchestrationRun,
    OrchestrationStep,
    PublishingJob,
    ReleaseManifest,
    RepositoryConnection,
    SigningProfile,
    StoreListingApproval,
    StoreListingVersion,
    utc_now,
)
from backend.orchestration import fixtures
from backend.orchestration.registry import agent
from backend.package_leases import current_lease
from backend.settings import settings

TERMINAL_OK = {"completed", "skipped"}
LISTING_MOCK_LOCALES = {"en-US", "en-GB"}
PLANNED_OPERATIONS = (
    "create_edit",
    "upload_aab",
    "sync_listing",
    "upload_image",
    "update_track",
    "validate_edit",
    "commit_edit",
)
NO_EXTERNAL_ACTION = (
    "This approval does not authorize any Google Play or Play Console action; each "
    "mutation keeps its own fresh, operation-bound approval."
)


@dataclass
class OutputRef:
    kind: str
    ref_id: str
    sha256: str | None = None
    commit_sha: str | None = None
    simulated: bool = False
    details: dict = field(default_factory=dict)


@dataclass
class ApprovalNeed:
    kind: str
    subject_kind: str
    subject_id: str
    summary: str
    resolution_path: str | None = None
    fingerprint: str | None = None
    delegated: bool = True
    satisfied: bool = False
    blocking: bool = True
    details: dict = field(default_factory=dict)


@dataclass
class StepOutcome:
    status: str
    summary: dict = field(default_factory=dict)
    outputs: list[OutputRef] = field(default_factory=list)
    waiting_reason: str | None = None
    missing_inputs: list[str] = field(default_factory=list)
    approvals: list[ApprovalNeed] = field(default_factory=list)
    external: tuple[str, str] | None = None
    error_code: str | None = None
    error_message: str | None = None
    retryable: bool = False
    release_resources: bool = False


@dataclass
class StepContext:
    db: Session
    run: OrchestrationRun
    step: OrchestrationStep
    application: Application
    inputs: dict[str, list[OrchestrationArtifactRef]]

    @property
    def options(self) -> dict:
        return self.run.input_snapshot.get("options", {})

    @property
    def mode(self) -> str:
        return self.run.execution_mode

    @property
    def simulated(self) -> bool:
        return self.run.simulated

    @property
    def actor(self) -> str:
        return f"workflow:{self.run.requested_by}"[:120]

    def ref(self, step_key: str, kind: str | None = None) -> OrchestrationArtifactRef | None:
        refs = self.refs(step_key, kind)
        return refs[0] if refs else None

    def refs(self, step_key: str, kind: str | None = None) -> list[OrchestrationArtifactRef]:
        return [
            item
            for item in self.inputs.get(step_key, [])
            if item.valid and (kind is None or item.ref_kind == kind)
        ]

    def app_path(self, suffix: str) -> str:
        return f"/applications/{self.application.id}{suffix}"


def waiting_input(reason: str, missing: list[str] | None = None, **summary) -> StepOutcome:
    return StepOutcome(
        "waiting_developer_input",
        waiting_reason=reason[:500],
        missing_inputs=missing or [reason[:300]],
        summary=summary,
    )


def from_http_error(exc: HTTPException, context: str) -> StepOutcome:
    detail = str(exc.detail)[:400]
    if exc.status_code >= 500 and exc.status_code not in {501}:
        return StepOutcome(
            "failed",
            error_code="transient_failure",
            error_message=f"{context}: {detail}",
            retryable=True,
        )
    return waiting_input(f"{context}: {detail}", [detail])


# --- shared helpers ------------------------------------------------------------------


def _storage_root() -> Path:
    return Path(settings.orchestration_storage_dir).expanduser().resolve()


def disk_shortfall(path: Path | None = None) -> str | None:
    target = path or _storage_root()
    probe = target
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    try:
        free_mb = shutil.disk_usage(probe).free // (1024 * 1024)
    except OSError:
        return None
    if free_mb < settings.orchestration_min_free_disk_mb:
        return (
            f"Only {free_mb} MB free at the storage location; "
            f"{settings.orchestration_min_free_disk_mb} MB is required"
        )
    return None


def _package(ctx: StepContext) -> str:
    return fixtures.fixture_package(ctx.application.name, ctx.application.package_name)


def _fixture(ctx: StepContext) -> dict[str, str]:
    revision = int(ctx.options.get("fixture_revision") or 1)
    return fixtures.fixture_files(ctx.application.name, _package(ctx), revision)


def _summary_value(summary: dict, key: str):
    item = (summary.get("summary") or {}).get(key)
    return item.get("value") if isinstance(item, dict) else None


def package_uncertainty(db: Session, application: Application) -> list[str]:
    """Unresolved external outcomes that must be reconciled before any further preparation."""
    reasons = []
    if application.package_name:
        lease = current_lease(db, application.package_name)
        if lease and lease.state == "blocked":
            reasons.append(
                f"Package lease is blocked by an uncertain {lease.owner_kind} operation ({lease.owner_id})"
            )
    unknown_publishing = db.scalar(
        select(func.count())
        .select_from(PublishingJob)
        .where(
            PublishingJob.application_id == application.id,
            PublishingJob.state.in_(("unknown", "blocked")),
        )
    )
    if unknown_publishing:
        reasons.append(f"{unknown_publishing} Publishing API operation(s) have unknown outcomes")
    unknown_browser = db.scalar(
        select(func.count())
        .select_from(BrowserJob)
        .where(BrowserJob.application_id == application.id, BrowserJob.state == "unknown")
    )
    if unknown_browser:
        reasons.append(f"{unknown_browser} Play Console browser job(s) have unknown outcomes")
    return reasons


def _uncertain_outcome(ctx: StepContext, reasons: list[str]) -> StepOutcome:
    return StepOutcome(
        "unknown_external_outcome",
        waiting_reason="Reconcile uncertain external operations in Play Console before continuing",
        missing_inputs=reasons,
        approvals=[
            ApprovalNeed(
                kind="manual_reconciliation",
                subject_kind="package",
                subject_id=(ctx.application.package_name or ctx.application.id)[:64],
                summary="Manually reconcile uncertain Play operations with recorded evidence",
                resolution_path=ctx.app_path("/google-play"),
                details={"reasons": reasons},
            )
        ],
        error_code="external_outcome_unknown",
    )


def acquire_slot(db: Session, kind: str, limit: int, run_id: str, step_id: str) -> str | None:
    """Take one of ``limit`` slots atomically; a slot held by this step is re-confirmed."""
    from sqlalchemy import and_, or_, update
    from sqlalchemy.exc import IntegrityError

    now = utc_now()
    for index in range(limit):
        key = f"{kind}:{index}"
        changed = db.execute(
            update(OrchestrationResourceLock)
            .where(
                OrchestrationResourceLock.resource_key == key,
                or_(
                    OrchestrationResourceLock.state == "released",
                    OrchestrationResourceLock.owner_step_id == step_id,
                    and_(
                        OrchestrationResourceLock.expires_at.is_not(None),
                        OrchestrationResourceLock.expires_at < now,
                    ),
                ),
            )
            .values(
                state="held",
                owner_run_id=run_id,
                owner_step_id=step_id,
                lease_generation=OrchestrationResourceLock.lease_generation + 1,
                expires_at=None,
                updated_at=now,
            )
            .execution_options(synchronize_session=False)
        ).rowcount
        if changed == 1:
            return key
        if db.get(OrchestrationResourceLock, key) is None:
            try:
                with db.begin_nested():
                    db.add(
                        OrchestrationResourceLock(
                            resource_key=key,
                            resource_kind=kind,
                            owner_run_id=run_id,
                            owner_step_id=step_id,
                            state="held",
                            lease_generation=1,
                            updated_at=now,
                        )
                    )
                    db.flush()
                return key
            except IntegrityError:
                continue
    return None


def release_slots(db: Session, step_id: str, kind: str | None = None) -> None:
    query = select(OrchestrationResourceLock).where(OrchestrationResourceLock.owner_step_id == step_id)
    if kind:
        query = query.where(OrchestrationResourceLock.resource_kind == kind)
    for row in db.scalars(query):
        row.state, row.owner_run_id, row.owner_step_id = "released", None, None
        row.expires_at = None


def workflow_gate_approved(ctx: StepContext, kind: str, subject_id: str, fingerprint: str | None) -> bool:
    row = ctx.db.scalar(
        select(OrchestrationApprovalRequest).where(
            OrchestrationApprovalRequest.step_id == ctx.step.id,
            OrchestrationApprovalRequest.approval_kind == kind,
            OrchestrationApprovalRequest.subject_id == subject_id,
        )
    )
    return bool(
        row
        and row.state == "approved"
        and not row.delegated
        and (fingerprint is None or row.subject_fingerprint == fingerprint)
    )


# --- GitHub Repository Agent ---------------------------------------------------------


def resolve_repository(ctx: StepContext) -> StepOutcome:
    connection = ctx.db.scalar(
        select(RepositoryConnection).where(RepositoryConnection.application_id == ctx.application.id)
    )
    if ctx.simulated:
        if not ctx.application.simulated:
            return StepOutcome(
                "failed", error_code="simulation_isolation",
                error_message="Simulated workflows only run for simulated applications",
            )
        if connection is None:
            connection = RepositoryConnection(
                application_id=ctx.application.id,
                owner=fixtures.FIXTURE_OWNER,
                repository=fixtures.FIXTURE_REPOSITORY,
                visibility="simulated",
                default_branch=fixtures.FIXTURE_BRANCH,
                repository_size_kb=1,
            )
            ctx.db.add(connection)
            ctx.db.commit()
        return StepOutcome(
            "completed",
            summary={"repository": f"{fixtures.FIXTURE_OWNER}/{fixtures.FIXTURE_REPOSITORY}", "simulated": True},
            outputs=[OutputRef("repository_connection", connection.id, simulated=True, details={"fixture": True})],
        )
    if connection is None:
        from backend.api.routes import validate_repository

        try:
            validate_repository(ctx.application.id, ctx.db, ctx.actor)
        except HTTPException as exc:
            return from_http_error(exc, "Repository validation")
        connection = ctx.db.scalar(
            select(RepositoryConnection).where(
                RepositoryConnection.application_id == ctx.application.id
            )
        )
    return StepOutcome(
        "completed",
        summary={
            "repository": f"{connection.owner}/{connection.repository}",
            "visibility": connection.visibility,
            "default_branch": connection.default_branch,
        },
        outputs=[OutputRef("repository_connection", connection.id)],
    )


def resolve_commit(ctx: StepContext) -> StepOutcome:
    if ctx.simulated:
        sha = fixtures.fixture_commit(_fixture(ctx))
        branch = fixtures.FIXTURE_BRANCH
    else:
        from backend.integrations.github import GitHubError, configured_client

        connection = ctx.db.scalar(
            select(RepositoryConnection).where(
                RepositoryConnection.application_id == ctx.application.id
            )
        )
        if connection is None:
            return waiting_input("Validate the repository connection first")
        branch = ctx.options.get("branch") or connection.default_branch
        requested = ctx.options.get("commit_sha")
        try:
            github = configured_client()
            if requested:
                commits = github.commits(connection.owner, connection.repository, branch)
                if not any(item["commit_sha"] == requested for item in commits):
                    return waiting_input(
                        "The selected commit is not in the selected branch's recent history",
                        ["Select a commit from the branch history"],
                    )
            sha = github.commit(connection.owner, connection.repository, requested or branch)
        except GitHubError as exc:
            retryable = getattr(exc, "status_code", 500) >= 500
            return StepOutcome(
                "failed",
                error_code="transient_failure" if retryable else "github_error",
                error_message=str(exc)[:400],
                retryable=retryable,
            )
    return StepOutcome(
        "completed",
        summary={"commit_sha": sha, "branch": branch, "simulated": ctx.simulated},
        outputs=[OutputRef("commit", sha, commit_sha=sha, simulated=ctx.simulated)],
    )


# --- Android Analyzer Agent --------------------------------------------------------------


def _analysis_outcome(ctx: StepContext, report: AnalysisReport) -> StepOutcome:
    if report.commit_sha != ctx.run.commit_sha:
        return StepOutcome(
            "failed", error_code="analysis_commit_mismatch",
            error_message="Analysis report is not bound to the run's exact commit",
        )
    summary = report.summary or {}
    return StepOutcome(
        "completed",
        summary={
            "package_name": _summary_value(summary, "application_id"),
            "application_name": _summary_value(summary, "application_name"),
            "version_code": _summary_value(summary, "version_code"),
            "version_name": _summary_value(summary, "version_name"),
            "simulated": bool(summary.get("simulated")),
            "findings": len(summary.get("findings", [])),
        },
        outputs=[
            OutputRef(
                "analysis_report",
                report.id,
                commit_sha=report.commit_sha,
                simulated=bool(summary.get("simulated")),
            )
        ],
    )


def analyze_android_step(ctx: StepContext) -> StepOutcome:
    commit = ctx.run.commit_sha
    if not commit:
        return StepOutcome("failed", error_code="commit_unresolved", error_message="No commit bound")
    existing = [
        report
        for report in ctx.db.scalars(
            select(AnalysisReport)
            .where(
                AnalysisReport.application_id == ctx.application.id,
                AnalysisReport.commit_sha == commit,
                AnalysisReport.analyzer_version == ANALYZER_VERSION,
            )
            .order_by(AnalysisReport.created_at.desc())
        )
        if bool((report.summary or {}).get("simulated")) == ctx.simulated
    ]
    if existing:
        return _analysis_outcome(ctx, existing[0])
    if ctx.simulated:
        from backend.workers.analysis import persist_analysis_report

        connection = ctx.db.scalar(
            select(RepositoryConnection).where(
                RepositoryConnection.application_id == ctx.application.id
            )
        )
        attempts = ctx.db.scalar(
            select(func.count())
            .select_from(AnalysisJob)
            .where(AnalysisJob.application_id == ctx.application.id, AnalysisJob.commit_sha == commit)
        ) or 0
        job = AnalysisJob(
            application_id=ctx.application.id,
            repository_connection_id=connection.id,
            branch=fixtures.FIXTURE_BRANCH,
            commit_sha=commit,
            attempt_index=attempts + 1,
            status="running",
            progress="Simulated fixture analysis",
            analyzer_version=ANALYZER_VERSION,
            worker_id=f"orchestrator-{ctx.step.id[:8]}",
        )
        ctx.db.add(job)
        ctx.db.flush()
        report = analyze_android(_fixture(ctx))
        report["simulated"] = True
        report["simulation_notice"] = (
            "Deterministic fixture repository analyzed by the real static analyzer. "
            "Simulated evidence can never enter a release manifest."
        )
        record = persist_analysis_report(ctx.db, job, report)
        job.status, job.progress, job.worker_id = "completed", "Simulated analysis complete", None
        ctx.db.commit()
        return _analysis_outcome(ctx, record)
    if ctx.step.external_id:
        job = ctx.db.get(AnalysisJob, ctx.step.external_id)
        if job and job.status == "completed":
            report = ctx.db.scalar(select(AnalysisReport).where(AnalysisReport.job_id == job.id))
            if report:
                return _analysis_outcome(ctx, report)
        if job and job.status in {"queued", "running"}:
            return StepOutcome(
                "waiting_external",
                waiting_reason=f"Analysis job {job.id[:8]}: {job.progress}",
                external=("analysis_job", job.id),
            )
        return StepOutcome(
            "failed",
            error_code="transient_failure",
            error_message=(job.error if job else "Analysis job disappeared") or "Analysis failed",
            retryable=True,
        )
    from backend.api.routes import start_analysis
    from backend.api.schemas import AnalysisStart

    try:
        result = start_analysis(
            ctx.application.id,
            AnalysisStart(commit_sha=commit, branch=ctx.options.get("branch")),
            ctx.db,
            ctx.actor,
        )
    except HTTPException as exc:
        return from_http_error(exc, "Analysis could not be queued")
    return StepOutcome(
        "waiting_external",
        waiting_reason="Analysis queued in the persistent analysis worker",
        external=("analysis_job", result["id"]),
    )


# --- Android Build and Signing Agent ---------------------------------------------------


def _signing_profile_need(ctx: StepContext) -> StepOutcome | None:
    profile_id = ctx.options.get("signing_profile_id")
    if not profile_id:
        return waiting_input(
            "Select a production-approved signing profile for the release build",
            ["signing_profile_id"],
        )
    profile = ctx.db.get(SigningProfile, profile_id)
    if not profile or profile.application_id != ctx.application.id:
        return waiting_input("The selected signing profile does not belong to this application")
    if profile.test_only:
        return waiting_input("Test-only signing keys are never eligible for publishing")
    expected = (profile.expected_upload_certificate_sha256 or "").replace(":", "").lower()
    actual = (profile.certificate_sha256 or "").replace(":", "").lower()
    if not profile.production_approved_at or not expected or expected != actual:
        return StepOutcome(
            "waiting_approval",
            waiting_reason="Production signing requires the signing profile's own approval",
            approvals=[
                ApprovalNeed(
                    kind="release_signing",
                    subject_kind="signing_profile",
                    subject_id=profile.id,
                    fingerprint=expected or None,
                    summary="Approve production signing against the expected upload certificate",
                    resolution_path=ctx.app_path(f"/signing-profiles/{profile.id}/approve-production"),
                )
            ],
        )
    return None


def build_release(ctx: StepContext) -> StepOutcome:
    analysis = ctx.ref("analyze_android", "analysis_report")
    if analysis is None:
        return StepOutcome("failed", error_code="missing_input", error_message="Analysis report missing")
    report = ctx.db.get(AnalysisReport, analysis.ref_id)
    if ctx.simulated:
        shortfall = disk_shortfall()
        if shortfall:
            return waiting_input(shortfall)
        version_code = int(_summary_value(report.summary, "version_code") or 1)
        package = _summary_value(report.summary, "application_id") or _package(ctx)
        data = fixtures.simulated_artifact_bytes(package, ctx.run.commit_sha, version_code)
        digest = hashlib.sha256(data).hexdigest()
        # Short layout keeps paths under the Windows MAX_PATH limit; the full digest is in the ref.
        relative = Path("sim") / ctx.run.id / f"{digest[:16]}-SIMULATED-aab.txt"
        path = _storage_root() / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            with path.open("xb") as handle:
                handle.write(data)
        return StepOutcome(
            "completed",
            summary={"artifact": "simulated", "sha256": digest, "publishing_eligible": False},
            outputs=[
                OutputRef(
                    "simulated_aab",
                    digest,
                    sha256=digest,
                    commit_sha=ctx.run.commit_sha,
                    simulated=True,
                    details={
                        "relative_path": relative.as_posix(),
                        "publishing_eligible": False,
                        "notice": "Explicitly simulated placeholder; not an Android App Bundle",
                        "version_code": version_code,
                        "package_name": package,
                    },
                )
            ],
        )
    capability = agent("android_build_signing").capability(ctx.mode)
    if not capability.available:
        return waiting_input(capability.detail, list(capability.missing))
    need = _signing_profile_need(ctx)
    if need:
        return need
    if ctx.step.external_id:
        build = ctx.db.get(BuildJob, ctx.step.external_id)
        if build and build.status in {"queued", "running"}:
            return StepOutcome(
                "waiting_external",
                waiting_reason=f"Build job {build.id[:8]}: {build.progress}",
                external=("build_job", build.id),
            )
        if build and build.status == "completed":
            artifacts = list(
                ctx.db.scalars(
                    select(BuildArtifact).where(
                        BuildArtifact.job_id == build.id, BuildArtifact.artifact_type == "aab"
                    )
                )
            )
            if not artifacts:
                return StepOutcome(
                    "failed", error_code="artifact_missing",
                    error_message="Build completed without an AAB artifact", release_resources=True,
                )
            return StepOutcome(
                "completed",
                summary={"build_job_id": build.id, "artifacts": len(artifacts)},
                outputs=[
                    OutputRef("build_artifact", item.id, sha256=item.sha256, commit_sha=build.commit_sha)
                    for item in artifacts
                ],
                release_resources=True,
            )
        return StepOutcome(
            "failed",
            error_code=(build.error_category if build else None) or "build_failed",
            error_message=((build.error if build else None) or "Build failed")[:400],
            release_resources=True,
        )
    shortfall = disk_shortfall(Path(settings.build_artifact_dir).expanduser())
    if shortfall:
        return waiting_input(shortfall)
    slot = acquire_slot(
        ctx.db, "build_slot", settings.orchestration_max_concurrent_builds, ctx.run.id, ctx.step.id
    )
    if slot is None:
        ctx.db.rollback()
        return StepOutcome(
            "waiting_external",
            waiting_reason=(
                f"Waiting for a free build slot (limit {settings.orchestration_max_concurrent_builds})"
            ),
        )
    ctx.db.commit()
    from backend.api.routes import start_build
    from backend.api.schemas import BuildStart

    try:
        result = start_build(
            ctx.application.id,
            BuildStart(
                commit_sha=ctx.run.commit_sha,
                branch=ctx.options.get("branch"),
                module_path=ctx.options.get("module_path") or ":app",
                variant=ctx.options.get("variant") or "release",
                artifact_type="aab",
                sign_release=True,
                signing_profile_id=ctx.options.get("signing_profile_id"),
            ),
            ctx.db,
            ctx.actor,
        )
    except HTTPException as exc:
        release_slots(ctx.db, ctx.step.id)
        ctx.db.commit()
        return from_http_error(exc, "Build could not be queued")
    return StepOutcome(
        "waiting_external",
        waiting_reason="Release build queued in the isolated build worker",
        external=("build_job", result["id"]),
    )


VALIDATION_FIELDS = (
    "structural_validation",
    "bundletool_validation",
    "signature_status",
    "publishing_eligibility",
    "native_library_compatibility",
)


def validate_artifacts(ctx: StepContext) -> StepOutcome:
    if ctx.simulated:
        ref = ctx.ref("build_release", "simulated_aab")
        if ref is None:
            return StepOutcome("failed", error_code="missing_input", error_message="No simulated artifact")
        path = _storage_root() / ref.details["relative_path"]
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != ref.sha256:
            return StepOutcome(
                "failed", error_code="artifact_integrity", error_message="Simulated artifact changed"
            )
        return StepOutcome(
            "completed",
            summary={
                "validation": "simulated: no bundletool, apksigner or validator image was run",
                "publishing_eligible": False,
            },
            outputs=[
                OutputRef(
                    "validated_simulated_aab",
                    ref.ref_id,
                    sha256=ref.sha256,
                    commit_sha=ref.commit_sha,
                    simulated=True,
                    details={**ref.details, "integrity_checked": True},
                )
            ],
        )
    findings = []
    outputs = []
    profile = ctx.db.get(SigningProfile, ctx.options.get("signing_profile_id") or "")
    expected = ((profile.expected_upload_certificate_sha256 if profile else "") or "").replace(":", "").lower()
    for ref in ctx.refs("build_release", "build_artifact"):
        artifact = ctx.db.get(BuildArtifact, ref.ref_id)
        validation = (artifact.validation if artifact else {}) or {}
        if not artifact or artifact.sha256 != ref.sha256:
            findings.append("Artifact record changed after the build step")
            continue
        if validation.get("structural_validation") != "passed":
            findings.append("Structural validation did not pass")
        if validation.get("bundletool_validation") != "passed":
            findings.append("bundletool validation did not pass")
        if validation.get("signature_status") != "signed":
            findings.append("AAB is not signed")
        certificate = str(validation.get("certificate_sha256") or "").replace(":", "").lower()
        if not expected or certificate != expected:
            findings.append("Signing certificate does not match the expected upload certificate")
        if validation.get("publishing_eligibility") in {"ineligible", "unknown", None}:
            findings.append("Publishing eligibility is ineligible or unknown")
        if validation.get("native_library_compatibility") not in {"passed", "no_native_libraries"}:
            findings.append("Native-library compatibility is unknown or failed")
        if ctx.application.package_name and validation.get("application_id") != ctx.application.package_name:
            findings.append("Validated package differs from the application package")
        outputs.append(
            OutputRef(
                "validated_aab",
                artifact.id,
                sha256=artifact.sha256,
                commit_sha=ref.commit_sha,
                details={key: validation.get(key) for key in VALIDATION_FIELDS},
            )
        )
    if findings or not outputs:
        return waiting_input(
            "Independent artifact validation is incomplete", findings or ["No AAB artifact"]
        )
    return StepOutcome("completed", summary={"validated_artifacts": len(outputs)}, outputs=outputs)


# --- Creative Asset Agent ------------------------------------------------------------


def _expected_package(ctx: StepContext) -> str | None:
    if ctx.application.package_name:
        return ctx.application.package_name
    analysis = ctx.ref("analyze_android", "analysis_report")
    report = ctx.db.get(AnalysisReport, analysis.ref_id) if analysis else None
    return _summary_value(report.summary, "application_id") if report else None


def _file_sha256(path: Path) -> str | None:
    if not path.is_file() or path.is_symlink():
        return None
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def capture_required(ctx: StepContext) -> bool:
    return ctx.options.get("gameplay_capture") == "required"


def verify_gameplay_capture(ctx: StepContext, *, require_approval: bool) -> str | None:
    """Required capture evidence: real, unmodified, from the selected APK and release commit."""
    from backend.api.routes import _asset_path
    from backend.database.models import CaptureJob

    refs = ctx.refs("capture_gameplay", "gameplay_capture") or []
    if not refs:
        return "Required gameplay capture produced no verified screenshot"
    selected = ctx.db.get(BuildArtifact, ctx.options.get("capture_apk_artifact_id") or "")
    approved = {
        ref.ref_id: ref.sha256 for ref in ctx.refs("approve_creative_assets", "approved_asset") or []
    }
    for ref in refs:
        asset = ctx.db.get(AssetVersion, ref.ref_id)
        if (
            asset is None
            or asset.application_id != ctx.application.id
            or asset.kind != "actual-gameplay-capture"
            or asset.sha256 != ref.sha256
        ):
            return "A gameplay screenshot no longer matches its recorded checksum"
        try:
            on_disk = _file_sha256(_asset_path(asset))
        except HTTPException:
            on_disk = None
        if on_disk != asset.sha256:
            return "A gameplay screenshot file is missing or was modified"
        job = ctx.db.get(CaptureJob, (asset.provenance or {}).get("capture_id") or "")
        if job is None or job.application_id != ctx.application.id:
            return "A gameplay screenshot is not linked to a capture job of this application"
        if job.source_commit_sha != ctx.run.commit_sha:
            return "Gameplay screenshots were captured from a different commit"
        if selected is None or job.artifact_sha256 != selected.sha256:
            return "Gameplay screenshots were not captured from the selected APK"
        if require_approval and approved.get(asset.id) != asset.sha256:
            return "Every required gameplay screenshot must be approved for this release"
    return None


def revalidate_capture(ctx: StepContext) -> str | None:
    if not capture_required(ctx):
        return None
    return verify_gameplay_capture(ctx, require_approval=False)


def _capture_missing(ctx: StepContext) -> list[str]:
    """Every capture prerequisite is checked explicitly; nothing is assumed ready."""
    from backend.api.routes import detect_adb_devices
    from backend.database.models import ScreenshotScenario

    options = ctx.options
    missing = []
    readiness = detect_adb_devices()
    if not readiness.get("adb_path"):
        missing.append("ADB is not available on the backend host")
    artifact = ctx.db.get(BuildArtifact, options.get("capture_apk_artifact_id") or "")
    build = ctx.db.get(BuildJob, artifact.job_id) if artifact else None
    if artifact is None:
        missing.append("Select a verified APK built from the release commit (capture_apk_artifact_id)")
    elif (
        artifact.artifact_type != "apk"
        or build is None
        or build.application_id != ctx.application.id
        or build.status != "completed"
    ):
        missing.append("The selected capture artifact is not a completed APK of this application")
    elif build.commit_sha != ctx.run.commit_sha:
        missing.append("The selected APK was not built from the release commit")
    elif not (artifact.validation or {}).get("application_id"):
        missing.append("The selected APK has no independently validated package identity")
    elif (artifact.validation or {}).get("application_id") != _expected_package(ctx):
        missing.append(
            "The selected APK package does not match the analyzed application package"
        )
    serial = options.get("capture_device_serial")
    if not serial:
        missing.append("Select an online emulator or device (capture_device_serial)")
    elif readiness.get("adb_path") and not any(
        item.get("serial") == serial for item in readiness.get("devices", [])
    ):
        missing.append("The selected device is not online")
    scenario = ctx.db.get(ScreenshotScenario, options.get("capture_scenario_id") or "")
    if scenario is None or scenario.application_id != ctx.application.id:
        missing.append("Select an inspected screenshot scenario for this application (capture_scenario_id)")
    return missing


def capture_gameplay(ctx: StepContext) -> StepOutcome:
    from backend.database.models import CaptureJob

    if ctx.options.get("gameplay_capture", "skip") != "required":
        return StepOutcome(
            "skipped",
            summary={
                "skipped": True,
                "reason": "Gameplay capture was not requested; no gameplay screenshots are claimed",
                "gameplay_screenshots": 0,
            },
        )
    if ctx.step.external_id:
        job = ctx.db.get(CaptureJob, ctx.step.external_id)
        if job and job.status in {"queued", "running"}:
            return StepOutcome(
                "waiting_external",
                waiting_reason=f"Capture job {job.id[:8]} is {job.status} on the selected device",
                external=("capture_job", job.id),
            )
        if job and job.status == "completed":
            captures = [
                asset
                for asset in ctx.db.scalars(
                    select(AssetVersion).where(
                        AssetVersion.application_id == ctx.application.id,
                        AssetVersion.kind == "actual-gameplay-capture",
                    )
                )
                if (asset.provenance or {}).get("capture_id") == job.id
            ]
            if not captures:
                return StepOutcome(
                    "failed",
                    error_code="capture_empty",
                    error_message="The capture finished without any gameplay screenshot",
                )
            selected = ctx.db.get(BuildArtifact, ctx.options.get("capture_apk_artifact_id") or "")
            if job.source_commit_sha != ctx.run.commit_sha or (
                selected is None or job.artifact_sha256 != selected.sha256
            ):
                return StepOutcome(
                    "failed",
                    error_code="capture_binding",
                    error_message="Capture was not made from the selected APK of the release commit",
                )
            return StepOutcome(
                "completed",
                summary={"capture_job_id": job.id, "gameplay_screenshots": len(captures)},
                outputs=[
                    OutputRef(
                        "gameplay_capture",
                        asset.id,
                        sha256=asset.sha256,
                        commit_sha=job.source_commit_sha,
                        details={"kind": "actual-gameplay-capture", "capture_id": job.id},
                    )
                    for asset in captures
                ],
            )
        return StepOutcome(
            "failed",
            error_code=(job.error_code if job else None) or "capture_failed",
            error_message="Gameplay capture did not complete; inspect the device and retry",
        )
    missing = _capture_missing(ctx)
    if missing:
        return waiting_input("Gameplay capture prerequisites are missing", missing)
    from backend.api.routes import run_screenshot_capture

    try:
        result = run_screenshot_capture(
            ctx.application.id,
            {
                "scenario_id": ctx.options["capture_scenario_id"],
                "artifact_id": ctx.options["capture_apk_artifact_id"],
                "device_serial": ctx.options["capture_device_serial"],
                "confirm_physical_device": bool(ctx.options.get("confirm_physical_device")),
            },
            ctx.db,
            ctx.actor,
        )
    except HTTPException as exc:
        return from_http_error(exc, "Gameplay capture could not be queued")
    return StepOutcome(
        "waiting_external",
        waiting_reason="Capture queued in the persistent capture worker",
        external=("capture_job", result["id"]),
    )


def generate_creative_assets(ctx: StepContext) -> StepOutcome:
    from backend.api.routes import generate_creative_asset

    shortfall = disk_shortfall(Path(settings.creative_asset_dir).expanduser())
    if shortfall:
        return waiting_input(shortfall)
    template = ctx.options.get("creative_template") or "clean-gameplay-showcase"
    analysis = ctx.ref("analyze_android", "analysis_report")
    report = ctx.db.get(AnalysisReport, analysis.ref_id) if analysis else None
    title = (_summary_value(report.summary, "application_name") if report else None) or ctx.application.name
    outputs = []
    for kind in ("icon", "feature-graphic"):
        try:
            result = generate_creative_asset(
                ctx.application.id,
                {
                    "kind": kind,
                    "template": template,
                    "title": str(title)[:80],
                    "release_binding": {"run_id": ctx.run.id, "commit_sha": ctx.run.commit_sha},
                },
                ctx.db,
                ctx.actor,
            )
        except HTTPException as exc:
            return from_http_error(exc, f"Creative {kind} generation")
        outputs.append(
            OutputRef(
                "asset_version",
                result["id"],
                sha256=result["sha256"],
                details={
                    "kind": kind,
                    "template": template,
                    "origin": "generated-marketing-graphic",
                    "release_commit": ctx.run.commit_sha,
                },
            )
        )
    return StepOutcome("completed", summary={"assets": len(outputs), "template": template}, outputs=outputs)


def approve_creative_assets(ctx: StepContext) -> StepOutcome:
    needs, outputs = [], []
    candidates = ctx.refs("generate_creative_assets", "asset_version") + ctx.refs(
        "capture_gameplay", "gameplay_capture"
    )
    for ref in candidates:
        asset = ctx.db.get(AssetVersion, ref.ref_id)
        approval = ctx.db.scalar(select(AssetApproval).where(AssetApproval.asset_version_id == ref.ref_id))
        errors = ctx.db.scalar(
            select(func.count())
            .select_from(AssetValidationFinding)
            .where(
                AssetValidationFinding.asset_version_id == ref.ref_id,
                AssetValidationFinding.severity == "error",
            )
        )
        approved = bool(
            asset
            and approval
            and approval.sha256 == asset.sha256 == ref.sha256
            and asset.approved_sha256 == asset.sha256
            and not errors
        )
        needs.append(
            ApprovalNeed(
                kind="creative_asset",
                subject_kind="asset_version",
                subject_id=ref.ref_id,
                fingerprint=ref.sha256,
                summary=f"Approve the {ref.details.get('kind', 'asset')} against its SHA-256",
                resolution_path=ctx.app_path(f"/assets/{ref.ref_id}/approve"),
                satisfied=approved,
            )
        )
        if approved:
            outputs.append(OutputRef("approved_asset", ref.ref_id, sha256=ref.sha256, details=ref.details))
    if not needs:
        return StepOutcome("failed", error_code="missing_input", error_message="No generated assets")
    if all(item.satisfied for item in needs):
        return StepOutcome("completed", summary={"approved_assets": len(outputs)}, outputs=outputs, approvals=needs)
    return StepOutcome(
        "waiting_approval",
        waiting_reason="Approve each generated asset in the Creative assets workspace",
        approvals=needs,
    )


def revalidate_assets(ctx: StepContext) -> str | None:
    for ref in ctx.refs("approve_creative_assets", "approved_asset") or []:
        asset = ctx.db.get(AssetVersion, ref.ref_id)
        if not asset or asset.approved_sha256 != ref.sha256 or asset.sha256 != ref.sha256:
            return "A creative asset approval no longer matches its checksum"
        binding = (asset.provenance or {}).get("release_binding") or {}
        if binding.get("commit_sha") not in (None, ctx.run.commit_sha):
            return "A creative asset is bound to a different release commit"
    return None


# --- Store Listing and ASO Agent -----------------------------------------------------


def generate_listing(ctx: StepContext) -> StepOutcome:
    from backend.api.routes import PAID_GENERATION_SCOPE, generate_store_listing
    from backend.api.schemas import ListingGenerate

    capability = agent("store_listing").capability(ctx.mode)
    if not capability.available:
        return waiting_input(capability.detail, list(capability.missing))
    locales = list(ctx.options.get("listing_languages") or ["en-US"])
    skipped = []
    if settings.ai_mode == "mock":
        skipped = [locale for locale in locales if locale not in LISTING_MOCK_LOCALES]
        locales = [locale for locale in locales if locale in LISTING_MOCK_LOCALES]
        if not locales:
            return waiting_input(
                "Mock generation supports English locales only; choose en-US or en-GB",
                [f"Unsupported mock locale: {locale}" for locale in skipped],
            )
    else:
        estimate = agent("store_listing").estimate(ctx.options)
        input_fingerprint, profile_commit = _listing_inputs(ctx)
        if profile_commit != ctx.run.commit_sha:
            return waiting_input(
                "The game profile is not bound to the run commit; review the profile before paid generation"
            )
        needs = []
        for locale in locales:
            reservation = _cost_reservation(
                ctx, locale, estimate["per_operation_usd"], input_fingerprint
            )
            needs.append(
                ApprovalNeed(
                    kind="ai_generation_cost",
                    subject_kind="cost_reservation",
                    subject_id=reservation.id,
                    fingerprint=_cost_fingerprint(reservation),
                    summary=(
                        f"Authorize one {locale} listing generation up to "
                        f"${reservation.estimated_usd:.4f} ({settings.openai_model or 'configured model'})"
                    ),
                    delegated=False,
                    satisfied=reservation.state in {"authorized", "settled"},
                    details={
                        "estimate": estimate,
                        "locale": locale,
                        "commit_sha": reservation.commit_sha,
                        "model": reservation.model,
                        "input_fingerprint": reservation.input_fingerprint,
                        "max_cost_usd": reservation.max_cost_usd,
                    },
                )
            )
        ctx.db.commit()
        if not all(item.satisfied for item in needs):
            return StepOutcome(
                "waiting_approval",
                waiting_reason="Paid AI generation needs explicit cost authorization for this run",
                approvals=needs,
            )
        remaining = budget_remaining(ctx.db)
        if remaining < estimate["usd"]:
            return waiting_input(
                f"Monthly AI budget has ${remaining:.4f} left; this run needs up to ${estimate['usd']:.4f}"
            )
    outputs = []
    for locale in locales:
        # Bound to the exact commit: a retry replays the same paid generation, while a new
        # commit can never replay a listing generated for an older one.
        token = None
        reservation = None
        if settings.ai_mode != "mock":
            reservation = _cost_reservation(
                ctx, locale, agent("store_listing").estimate(ctx.options)["per_operation_usd"],
                input_fingerprint,
            )
            if reservation.state not in {"authorized", "settled"}:
                return waiting_input("Paid AI generation authorization is no longer valid")
            token = PAID_GENERATION_SCOPE.set(
                {
                    "input_fingerprint": reservation.input_fingerprint,
                    "commit_sha": reservation.commit_sha,
                    "model": reservation.model,
                    "max_cost_usd": reservation.max_cost_usd or 0.0,
                }
            )
        key = generation_key(ctx, locale, reservation)
        try:
            result = generate_store_listing(
                ctx.application.id, ListingGenerate(locale=locale), ctx.db, ctx.actor, idempotency_key=key
            )
        except HTTPException as exc:
            if reservation is not None and _generation_failed(ctx, key):
                # The provider call failed (its cost was already settled conservatively).
                # Retire this authorization: the next pass requests a new one, with a new
                # idempotency key, instead of replaying the failure indefinitely.
                ctx.db.rollback()
                retired = ctx.db.get(OrchestrationCostReservation, reservation.id)
                retired.state, retired.settled_at = "failed", utc_now()
                ctx.db.commit()
                return waiting_input(
                    f"The paid {locale} generation failed at the provider; "
                    "approve a new cost authorization to try again"
                )
            return from_http_error(exc, f"{locale} listing generation")
        finally:
            if token is not None:
                PAID_GENERATION_SCOPE.reset(token)
        version = ctx.db.get(StoreListingVersion, result["version"]["id"])
        if version.source_commit_sha != ctx.run.commit_sha:
            return StepOutcome(
                "failed",
                error_code="listing_commit_mismatch",
                error_message="The generated listing is bound to a different analyzed commit",
            )
        if settings.ai_mode != "mock":
            _settle_cost(ctx, locale, input_fingerprint, result.get("job", {}).get("id"))
        outputs.append(
            OutputRef(
                "listing_version",
                version.id,
                sha256=version.content_sha256,
                commit_sha=version.source_commit_sha,
                details={"locale": locale, "provider": version.provider, "model": version.model},
            )
        )
    ctx.db.commit()
    return StepOutcome(
        "completed",
        summary={"locales": [ref.details["locale"] for ref in outputs], "skipped_locales": skipped},
        outputs=outputs,
    )


def budget_remaining(db: Session) -> float:
    from backend.listings import month_key

    month = db.get(AIUsageMonth, month_key())
    used = (month.reserved_usd + month.spent_usd) if month else 0.0
    return round(float(settings.ai_monthly_budget_usd) - used, 6)


def _listing_inputs(ctx: StepContext) -> tuple[str, str | None]:
    """Fingerprint of the exact confirmed facts the paid generation will send."""
    from backend.api.routes import _ensure_game_profile
    from backend.listings import confirmed_facts

    profile = _ensure_game_profile(ctx.db, ctx.application)
    ctx.db.commit()
    facts = confirmed_facts(profile.facts)
    digest = hashlib.sha256(
        json.dumps({"facts": facts, "commit": profile.source_commit_sha}, sort_keys=True).encode()
    ).hexdigest()
    return digest, profile.source_commit_sha


def _operation_key(locale: str, commit: str, input_fingerprint: str) -> str:
    """One authorization per locale, commit, inputs, provider/model and cost ceiling."""
    scope = hashlib.sha256(
        f"{settings.ai_mode}|{settings.openai_model}|{float(settings.ai_max_generation_cost_usd):.6f}".encode()
    ).hexdigest()
    return f"listing:{locale}:{commit[:12]}:{input_fingerprint[:12]}:{scope[:12]}"


# A reservation in one of these states can never authorize another call: a provider failure
# or a released authorization needs a fresh request that the developer approves again.
RETIRED_COST_STATES = frozenset({"failed", "released"})


def _reservations_for(ctx: StepContext, base: str) -> list[OrchestrationCostReservation]:
    return list(
        ctx.db.scalars(
            select(OrchestrationCostReservation)
            .where(
                OrchestrationCostReservation.step_id == ctx.step.id,
                or_(
                    OrchestrationCostReservation.operation_key == base,
                    OrchestrationCostReservation.operation_key.like(base + ":r%"),
                ),
            )
            .order_by(OrchestrationCostReservation.created_at)
        )
    )


def _current_reservation(
    ctx: StepContext, locale: str, input_fingerprint: str
) -> OrchestrationCostReservation | None:
    base = _operation_key(locale, ctx.run.commit_sha, input_fingerprint)
    live = [row for row in _reservations_for(ctx, base) if row.state not in RETIRED_COST_STATES]
    return live[-1] if live else None


def _generation_failed(ctx: StepContext, key: str) -> bool:
    from backend.database.models import AIGenerationJob

    stored = hashlib.sha256(f"{ctx.application.id}:{key}".encode()).hexdigest()
    # Reload from the database: the route recorded the failure with a bulk UPDATE.
    job = ctx.db.scalar(
        select(AIGenerationJob)
        .where(AIGenerationJob.idempotency_key == stored)
        .execution_options(populate_existing=True)
    )
    return job is not None and job.status == "failed"


def generation_key(ctx: StepContext, locale: str, reservation=None) -> str:
    """Idempotency key of one paid (or mock) generation. Each new authorization after a
    provider failure gets its own key, so a retry is a new, separately approved call
    instead of replaying the failed one forever."""
    key = f"orch-{ctx.run.id[:12]}-{ctx.step.id[:12]}-{ctx.run.commit_sha[:16]}-{locale}"
    suffix = reservation.operation_key.rpartition(":r")[2] if reservation is not None else ""
    if reservation is not None and ":r" in reservation.operation_key and suffix.isdigit():
        key += f"-r{suffix}"
    return key


def _cost_reservation(
    ctx: StepContext, locale: str, estimate: float, input_fingerprint: str
) -> OrchestrationCostReservation:
    base = _operation_key(locale, ctx.run.commit_sha, input_fingerprint)
    existing = _reservations_for(ctx, base)
    live = [item for item in existing if item.state not in RETIRED_COST_STATES]
    row = live[-1] if live else None
    if row is None:
        operation = base if not existing else f"{base}:r{len(existing)}"
        row = OrchestrationCostReservation(
            run_id=ctx.run.id,
            step_id=ctx.step.id,
            application_id=ctx.application.id,
            operation_key=operation,
            provider=settings.ai_mode,
            model=settings.openai_model or "unconfigured",
            estimated_usd=round(float(estimate), 6),
            max_cost_usd=round(float(settings.ai_max_generation_cost_usd), 6),
            commit_sha=ctx.run.commit_sha,
            input_fingerprint=input_fingerprint,
        )
        ctx.db.add(row)
        ctx.db.flush()
    return row


def cost_fingerprint(row: OrchestrationCostReservation) -> str:
    return hashlib.sha256(
        "|".join(
            [
                row.id,
                row.provider,
                row.model,
                f"{row.estimated_usd:.6f}",
                f"{(row.max_cost_usd or 0):.6f}",
                row.commit_sha or "",
                row.input_fingerprint or "",
            ]
        ).encode()
    ).hexdigest()


_cost_fingerprint = cost_fingerprint


def _settle_cost(
    ctx: StepContext, locale: str, input_fingerprint: str, generation_job_id: str | None
) -> None:
    row = _current_reservation(ctx, locale, input_fingerprint)
    if row is None:
        return
    usage = (
        ctx.db.scalar(select(AIUsageRecord).where(AIUsageRecord.job_id == generation_job_id))
        if generation_job_id
        else None
    )
    row.ai_generation_job_id = generation_job_id
    row.reported_usd = usage.cost_usd if usage else row.estimated_usd
    row.cost_is_estimate = bool(usage.cost_is_estimate) if usage else True
    row.state, row.settled_at = "settled", utc_now()


def approve_listing(ctx: StepContext) -> StepOutcome:
    needs, outputs = [], []
    for ref in ctx.refs("generate_listing", "listing_version"):
        version = ctx.db.get(StoreListingVersion, ref.ref_id)
        approval = ctx.db.scalar(
            select(StoreListingApproval).where(StoreListingApproval.version_id == ref.ref_id)
        )
        approved = bool(
            version
            and version.approved_at
            and approval
            and approval.content_sha256 == version.content_sha256 == ref.sha256
            and version.source_commit_sha == ctx.run.commit_sha
        )
        needs.append(
            ApprovalNeed(
                kind="store_listing",
                subject_kind="listing_version",
                subject_id=ref.ref_id,
                fingerprint=ref.sha256,
                summary=f"Approve the {ref.details.get('locale')} listing against its content checksum",
                resolution_path=ctx.app_path(f"/store-listing/versions/{ref.ref_id}/approve"),
                satisfied=approved,
            )
        )
        if approved:
            outputs.append(
                OutputRef(
                    "approved_listing",
                    ref.ref_id,
                    sha256=ref.sha256,
                    commit_sha=ref.commit_sha,
                    details=ref.details,
                )
            )
    if not needs:
        return StepOutcome("failed", error_code="missing_input", error_message="No listing versions")
    if all(item.satisfied for item in needs):
        return StepOutcome("completed", summary={"approved_listings": len(outputs)}, outputs=outputs, approvals=needs)
    return StepOutcome(
        "waiting_approval",
        waiting_reason="Approve each listing version in the Store listings workspace",
        approvals=needs,
    )


def revalidate_listing(ctx: StepContext) -> str | None:
    for ref in ctx.refs("approve_listing", "approved_listing"):
        version = ctx.db.get(StoreListingVersion, ref.ref_id)
        approval = ctx.db.scalar(
            select(StoreListingApproval).where(StoreListingApproval.version_id == ref.ref_id)
        )
        if (
            not version
            or not approval
            or version.content_sha256 != ref.sha256
            or approval.content_sha256 != ref.sha256
            or version.source_commit_sha != ctx.run.commit_sha
        ):
            return "An approved listing changed or no longer matches the run commit"
    return None


# --- Compliance Agent ----------------------------------------------------------------


def prepare_compliance(ctx: StepContext) -> StepOutcome:
    from backend.compliance import ComplianceStart, create_compliance_report

    analysis = ctx.ref("analyze_android", "analysis_report")
    if analysis is None:
        return StepOutcome("failed", error_code="missing_input", error_message="Analysis report missing")
    artifact = ctx.ref("validate_artifacts", "validated_aab")
    artifact_sha = artifact.sha256 if artifact else None
    existing = ctx.db.scalar(
        select(ComplianceReport)
        .where(
            ComplianceReport.application_id == ctx.application.id,
            ComplianceReport.analysis_report_id == analysis.ref_id,
            ComplianceReport.build_artifact_sha256.is_(None)
            if artifact_sha is None
            else ComplianceReport.build_artifact_sha256 == artifact_sha,
        )
        .order_by(ComplianceReport.created_at.desc())
    )
    if existing is None:
        try:
            created = create_compliance_report(
                ctx.application.id,
                ComplianceStart(build_artifact_id=artifact.ref_id if artifact else None),
                ctx.db,
                ctx.actor,
            )
        except HTTPException as exc:
            return from_http_error(exc, "Compliance report could not be prepared")
        existing = ctx.db.get(ComplianceReport, created["id"])
    if existing.analysis_report_id != analysis.ref_id or existing.commit_sha != ctx.run.commit_sha:
        return StepOutcome(
            "failed",
            error_code="compliance_analysis_mismatch",
            error_message="Compliance report is not bound to the run's analysis report",
        )
    return StepOutcome(
        "completed",
        summary={
            "readiness": existing.readiness,
            "artifact_bound": bool(existing.build_artifact_sha256),
            "simulated_artifact_bound": False,
        },
        outputs=[
            OutputRef(
                "compliance_report",
                existing.id,
                sha256=existing.evidence_fingerprint,
                commit_sha=existing.commit_sha,
            )
        ],
    )


def confirm_compliance(ctx: StepContext) -> StepOutcome:
    from backend.compliance import _current_report_fingerprint, _report_json

    ref = ctx.ref("prepare_compliance", "compliance_report")
    report = ctx.db.get(ComplianceReport, ref.ref_id) if ref else None
    if report is None:
        return StepOutcome("failed", error_code="missing_input", error_message="Compliance report missing")
    data = _report_json(ctx.db, report)
    approval = ctx.db.scalar(select(ComplianceApproval).where(ComplianceApproval.report_id == report.id))
    fingerprint = _current_report_fingerprint(ctx.db, report)
    approved = bool(
        approval
        and approval.evidence_fingerprint == fingerprint
        and not data.get("approval_stale")
        and data.get("readiness") in {"ready_for_submission_review", "approved_internally"}
    )
    need = ApprovalNeed(
        kind="compliance_confirmation",
        subject_kind="compliance_report",
        subject_id=report.id,
        fingerprint=fingerprint,
        summary="Confirm data practices, audience and policy, then approve the compliance report",
        resolution_path=ctx.app_path(f"/compliance/{report.id}/approve"),
        satisfied=approved,
        details={"missing": (data.get("readiness_details") or {}).get("missing", [])[:20]},
    )
    if approved:
        return StepOutcome(
            "completed",
            summary={"readiness": data.get("readiness")},
            outputs=[
                OutputRef(
                    "approved_compliance",
                    report.id,
                    sha256=fingerprint,
                    commit_sha=report.commit_sha,
                )
            ],
            approvals=[need],
        )
    missing = need.details["missing"]
    status = "waiting_approval" if not missing else "waiting_developer_input"
    return StepOutcome(
        status,
        waiting_reason=(
            "Developer confirmations are required in the Compliance workspace"
            if missing
            else "Approve the ready compliance report in the Compliance workspace"
        ),
        missing_inputs=missing,
        approvals=[need],
    )


def revalidate_compliance(ctx: StepContext) -> str | None:
    from backend.compliance import _current_report_fingerprint

    ref = ctx.ref("confirm_compliance", "approved_compliance")
    if not ref:
        return None
    report = ctx.db.get(ComplianceReport, ref.ref_id)
    approval = ctx.db.scalar(select(ComplianceApproval).where(ComplianceApproval.report_id == ref.ref_id))
    if not report or not approval or _current_report_fingerprint(ctx.db, report) != ref.sha256:
        return "Compliance evidence or answers changed after approval"
    if approval.evidence_fingerprint != ref.sha256:
        return "Compliance approval no longer matches current evidence"
    return None


# --- Quality Assurance Agent -----------------------------------------------------------


def qa_review(ctx: StepContext) -> StepOutcome:
    findings: list[dict] = []

    def add(severity: str, code: str, message: str) -> None:
        findings.append({"severity": severity, "code": code, "message": message})

    commit = ctx.run.commit_sha
    analysis = ctx.ref("analyze_android", "analysis_report")
    report = ctx.db.get(AnalysisReport, analysis.ref_id) if analysis else None
    if not report or report.commit_sha != commit or report.application_id != ctx.application.id:
        add("error", "analysis_binding", "Analysis report is not bound to this application and commit")
    package = _summary_value(report.summary, "application_id") if report else None
    if ctx.application.package_name and package and package != ctx.application.package_name:
        add("error", "package_mismatch", "Analyzed package differs from the application package")
    artifact = ctx.ref("validate_artifacts")
    if artifact is None:
        add("error", "artifact_missing", "No validated artifact reference")
    elif artifact.simulated:
        add("warning", "simulated_artifact", "Artifact is explicitly simulated and never publishable")
    elif artifact.commit_sha != commit:
        add("error", "artifact_commit", "Artifact was built from a different commit")
    for name, revalidate in (
        ("listing", revalidate_listing),
        ("assets", revalidate_assets),
        ("compliance", revalidate_compliance),
    ):
        reason = revalidate(ctx)
        if reason:
            add("error", f"{name}_stale", reason)
    if capture_required(ctx):
        problem = verify_gameplay_capture(ctx, require_approval=True)
        if problem:
            add("error", "gameplay_capture", problem)
    compliance_ref = ctx.ref("confirm_compliance", "approved_compliance")
    compliance = ctx.db.get(ComplianceReport, compliance_ref.ref_id) if compliance_ref else None
    if (
        compliance
        and artifact
        and not artifact.simulated
        and compliance.build_artifact_sha256 != artifact.sha256
    ):
        add("error", "compliance_artifact", "Compliance report is not bound to the validated AAB checksum")
    if compliance and artifact and artifact.simulated:
        add("info", "compliance_unbound", "Compliance report is not bound to a real AAB checksum in simulation")
    if ctx.simulated:
        add("info", "simulated_run", "Simulated evidence cannot qualify for a release manifest or live publishing")
    errors = [item for item in findings if item["severity"] == "error"]
    summary = {
        "findings": findings,
        "errors": len(errors),
        "live_eligible": False if ctx.simulated else not errors,
        "commit_sha": commit,
    }
    if errors:
        outcome = waiting_input(
            "QA review found blocking issues", [item["message"] for item in errors], **summary
        )
        return outcome
    return StepOutcome(
        "completed",
        summary=summary,
        outputs=[OutputRef("qa_report", hashlib.sha256(json.dumps(findings, sort_keys=True).encode()).hexdigest(), commit_sha=commit, simulated=ctx.simulated, details=summary)],
    )


# --- Google Play API Agent -------------------------------------------------------------


def _canonical(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()


def assemble_release_manifest(ctx: StepContext) -> StepOutcome:
    listings = ctx.refs("approve_listing", "approved_listing")
    assets = ctx.refs("approve_creative_assets", "approved_asset")
    compliance = ctx.ref("confirm_compliance", "approved_compliance")
    analysis = ctx.ref("analyze_android", "analysis_report")
    artifact = ctx.ref("validate_artifacts")
    if not (listings and compliance and analysis and artifact):
        return StepOutcome("failed", error_code="missing_input", error_message="Release evidence missing")
    track = ctx.options.get("target_track") or "internal"
    release_notes = ctx.options.get("release_notes") or {}
    required = ["upload_aab", "sync_listing", "update_track"] + (["upload_image"] if assets else [])
    if ctx.simulated:
        manifest = {
            "execution_mode": "simulated",
            "simulated": True,
            "live_eligible": False,
            "ineligibility_reasons": [
                "Artifact is an explicitly simulated placeholder, not a signed AAB",
                "Repository evidence comes from the deterministic fixture",
                "No independent validator, bundletool or upload certificate check was run",
            ],
            "application_id": ctx.application.id,
            "package_name": artifact.details.get("package_name"),
            "commit_sha": ctx.run.commit_sha,
            "analysis_report_id": analysis.ref_id,
            "artifact": {"kind": artifact.ref_kind, "sha256": artifact.sha256},
            "version_code": artifact.details.get("version_code"),
            "listing_versions": [{"id": ref.ref_id, "sha256": ref.sha256, "locale": ref.details.get("locale")} for ref in listings],
            "approved_creative_assets": [{"id": ref.ref_id, "sha256": ref.sha256} for ref in assets],
            "compliance_report_id": compliance.ref_id,
            "compliance_fingerprint": compliance.sha256,
            "track": track,
            "intended_status": "draft",
            "release_notes": release_notes,
            "required_operations": sorted(required),
        }
        fingerprint = _canonical(manifest)
        relative = Path("sim") / ctx.run.id / f"{fingerprint[:16]}-manifest.json"
        path = _storage_root() / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            path.write_text(json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8")
        return StepOutcome(
            "completed",
            summary={"fingerprint": fingerprint, "simulated": True, "live_eligible": False},
            outputs=[
                OutputRef(
                    "simulated_release_manifest",
                    fingerprint,
                    sha256=fingerprint,
                    commit_sha=ctx.run.commit_sha,
                    simulated=True,
                    details={"relative_path": relative.as_posix(), "manifest": manifest},
                )
            ],
        )
    from backend.publishing import ManifestRequest, create_manifest

    try:
        created = create_manifest(
            ctx.application.id,
            ManifestRequest(
                artifact_id=artifact.ref_id,
                analysis_report_id=analysis.ref_id,
                listing_version_id=listings[0].ref_id,
                additional_listing_version_ids=[ref.ref_id for ref in listings[1:]],
                compliance_report_id=compliance.ref_id,
                creative_asset_ids=[ref.ref_id for ref in assets],
                track=track,
                release_notes=release_notes,
                required_operations=required,
            ),
            ctx.db,
            ctx.actor,
        )
    except HTTPException as exc:
        return from_http_error(exc, "Release manifest evidence check")
    manifest = ctx.db.get(ReleaseManifest, created["id"])
    return StepOutcome(
        "completed",
        summary={
            "manifest_id": manifest.id,
            "fingerprint": manifest.fingerprint,
            "execution_mode": manifest.execution_mode,
        },
        outputs=[
            OutputRef(
                "release_manifest",
                manifest.id,
                sha256=manifest.fingerprint,
                commit_sha=manifest.commit_sha,
                details={"execution_mode": manifest.execution_mode, "track": manifest.track},
            )
        ],
    )


def _manifest_ref(ctx: StepContext) -> OrchestrationArtifactRef | None:
    return ctx.ref("assemble_release_manifest")


def developer_release_approval(ctx: StepContext) -> StepOutcome:
    manifest = _manifest_ref(ctx)
    if manifest is None:
        return StepOutcome("failed", error_code="missing_input", error_message="Manifest missing")
    need = ApprovalNeed(
        kind="workflow_gate",
        subject_kind=manifest.ref_kind,
        subject_id=manifest.ref_id,
        fingerprint=manifest.sha256,
        summary=(
            "Review the complete release package"
            + (" (simulated; never publishable)" if manifest.simulated else "")
            + ". "
            + NO_EXTERNAL_ACTION
        )[:500],
        delegated=False,
        details={"simulated": manifest.simulated},
    )
    need.satisfied = workflow_gate_approved(ctx, "workflow_gate", manifest.ref_id, manifest.sha256)
    if need.satisfied:
        return StepOutcome(
            "completed",
            summary={"approved_fingerprint": manifest.sha256, "authorizes_external_actions": False},
            outputs=[OutputRef("release_package_approval", manifest.ref_id, sha256=manifest.sha256, simulated=manifest.simulated)],
            approvals=[need],
        )
    return StepOutcome(
        "waiting_approval",
        waiting_reason="Developer review of the complete release package is required",
        approvals=[need],
    )


def revalidate_release_approval(ctx: StepContext) -> str | None:
    manifest = _manifest_ref(ctx)
    approval = ctx.ref("developer_release_approval", "release_package_approval")
    if manifest and approval and approval.sha256 != manifest.sha256:
        return "The release package changed after developer approval"
    return None


def _operation_plan(required: list[str]) -> list[dict]:
    steps = []
    for operation in PLANNED_OPERATIONS:
        if operation in {"create_edit", "validate_edit", "commit_edit"} or operation in required:
            steps.append(
                {
                    "operation": operation,
                    "requires_fresh_operation_approval": operation != "validate_edit",
                    "executed": False,
                }
            )
    return steps


def publishing_dry_run(ctx: StepContext) -> StepOutcome:
    uncertain = package_uncertainty(ctx.db, ctx.application)
    if uncertain:
        return _uncertain_outcome(ctx, uncertain)
    manifest_ref = _manifest_ref(ctx)
    checks: list[dict] = []
    if ctx.simulated:
        manifest = manifest_ref.details["manifest"]
        checks.append({"check": "track_is_internal", "passed": manifest["track"] == "internal"})
        checks.append({"check": "intended_status_draft", "passed": manifest["intended_status"] == "draft"})
        checks.append({"check": "live_eligible", "passed": False, "detail": "Simulated evidence"})
        plan = _operation_plan(manifest["required_operations"])
    else:
        from backend.publishing import _fresh_manifest

        manifest = ctx.db.get(ReleaseManifest, manifest_ref.ref_id)
        try:
            _fresh_manifest(ctx.db, manifest, manifest.execution_mode)
            checks.append({"check": "evidence_fresh", "passed": True})
        except HTTPException as exc:
            return from_http_error(exc, "Dry-run evidence freshness")
        checks.append({"check": "track_is_internal", "passed": manifest.track.casefold() == "internal"})
        checks.append({"check": "intended_status_draft", "passed": manifest.intended_status == "draft"})
        plan = _operation_plan(list(manifest.required_operations or []))
    failed = [item["check"] for item in checks if not item["passed"] and item["check"] != "live_eligible"]
    report = {
        "google_request_made": False,
        "external_mutation_performed": False,
        "checks": checks,
        "operation_plan": plan,
        "simulated": ctx.simulated,
    }
    if failed:
        return waiting_input("Dry-run checks failed", failed, **report)
    return StepOutcome(
        "completed",
        summary=report,
        outputs=[OutputRef("dry_run_report", _canonical(report), sha256=_canonical(report), simulated=ctx.simulated, details=report)],
    )


def console_readiness(ctx: StepContext) -> StepOutcome:
    from backend.console_agent import _testing_json, browser_readiness

    readiness = browser_readiness() if not ctx.simulated else {"visible_browser_available": False}
    connection = ctx.db.scalar(
        select(GooglePlayConnection).where(GooglePlayConnection.application_id == ctx.application.id)
    )
    tasks = []
    if not connection or connection.status != "verified":
        tasks.append("Create or verify the app in Play Console and the Publishing API connection (manual)")
    tasks += [
        "Complete legal declarations, content rating and app content forms manually",
        "Upload the first bundle manually if Play requires it before API edits",
        "Send changes for review manually in Play Console (never automated)",
    ]
    testing = _testing_json(ctx.db, ctx.application.id)
    if testing.get("account_requirement") == "closed_test_12_testers_14_days":
        tasks.append("Run a closed test with at least 12 opted-in testers for 14 days")
    elif testing.get("account_requirement") == "unknown":
        tasks.append("Record developer account type and creation date to determine testing requirements")
    ctx.db.rollback()
    return StepOutcome(
        "completed",
        summary={
            "browser_opened": False,
            "visible_browser_available": bool(readiness.get("visible_browser_available")),
            "live_browser_enabled": settings.console_browser_live_enabled,
            "manual_console_tasks": tasks,
        },
    )


def prepare_internal_testing(ctx: StepContext) -> StepOutcome:
    uncertain = package_uncertainty(ctx.db, ctx.application)
    if uncertain:
        return _uncertain_outcome(ctx, uncertain)
    manifest_ref = _manifest_ref(ctx)
    if ctx.simulated:
        plan = _operation_plan(manifest_ref.details["manifest"]["required_operations"])
        summary = {
            "prepared": True,
            "executed": False,
            "simulated": True,
            "operation_plan": plan,
            "note": "Simulated plan only; it cannot be executed against Google Play",
        }
        return StepOutcome("completed", summary=summary)
    manifest = ctx.db.get(ReleaseManifest, manifest_ref.ref_id)
    if manifest.execution_mode != "live" or manifest.track.casefold() != "internal":
        return waiting_input(
            "Internal testing preparation requires a live-mode manifest for the internal track",
            ["Verified live Publishing API connection", "GOOGLE_PLAY_LIVE_TEST_PACKAGES entry"],
        )
    plan = _operation_plan(list(manifest.required_operations or []))
    needs = []
    for item in plan:
        if not item["requires_fresh_operation_approval"]:
            continue
        done = ctx.db.scalar(
            select(PublishingJob.id).where(
                PublishingJob.manifest_id == manifest.id,
                PublishingJob.operation == item["operation"],
                PublishingJob.state == "completed",
            )
        )
        needs.append(
            ApprovalNeed(
                kind="edit_commit" if item["operation"] == "commit_edit" else "external_api_mutation",
                subject_kind="publishing_operation",
                subject_id=f"{manifest.id[:24]}:{item['operation']}"[:64],
                fingerprint=manifest.fingerprint,
                summary=f"Approve and run '{item['operation']}' in the Publishing workspace",
                resolution_path=ctx.app_path("/google-play"),
                satisfied=bool(done),
                blocking=False,
                details={"operation": item["operation"], "manifest_id": manifest.id},
            )
        )
    return StepOutcome(
        "completed",
        summary={
            "prepared": True,
            "executed": False,
            "manifest_id": manifest.id,
            "operation_plan": plan,
            "note": "Each operation needs its own fresh approval; nothing was sent to Google Play",
        },
        approvals=needs,
    )


HANDLERS: dict[str, Callable[[StepContext], StepOutcome]] = {
    "resolve_repository": resolve_repository,
    "resolve_commit": resolve_commit,
    "analyze_android": analyze_android_step,
    "build_release": build_release,
    "validate_artifacts": validate_artifacts,
    "capture_gameplay": capture_gameplay,
    "generate_creative_assets": generate_creative_assets,
    "approve_creative_assets": approve_creative_assets,
    "generate_listing": generate_listing,
    "approve_listing": approve_listing,
    "prepare_compliance": prepare_compliance,
    "confirm_compliance": confirm_compliance,
    "qa_review": qa_review,
    "assemble_release_manifest": assemble_release_manifest,
    "developer_release_approval": developer_release_approval,
    "publishing_dry_run": publishing_dry_run,
    "console_readiness": console_readiness,
    "prepare_internal_testing": prepare_internal_testing,
}

# Completed steps are rechecked every engine pass; a reason invalidates the step and
# every dependent step (and their approvals).
REVALIDATORS: dict[str, Callable[[StepContext], str | None]] = {
    "approve_listing": revalidate_listing,
    "approve_creative_assets": revalidate_assets,
    "capture_gameplay": revalidate_capture,
    "confirm_compliance": revalidate_compliance,
    "developer_release_approval": revalidate_release_approval,
}
