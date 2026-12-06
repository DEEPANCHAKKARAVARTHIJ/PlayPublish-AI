from datetime import UTC, datetime
from enum import StrEnum
from uuid import uuid4

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from backend.database.db import Base


def utc_now() -> datetime:
    return datetime.now(UTC)


class WorkflowStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    WAITING_APPROVAL = "waiting_approval"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class Application(Base):
    __tablename__ = "applications"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    repository_url: Mapped[str] = mapped_column(String(500), nullable=False)
    package_name: Mapped[str | None] = mapped_column(String(255))
    version_name: Mapped[str | None] = mapped_column(String(80))
    version_code: Mapped[int | None] = mapped_column(Integer)
    # Simulated applications hold only deterministic fixture evidence and are fully
    # isolated from real workflows, builds, listings, compliance and publishing.
    simulated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    workflows: Mapped[list["WorkflowRun"]] = relationship(back_populates="application")


class WorkflowRun(Base):
    __tablename__ = "workflow_runs"
    __table_args__ = (
        UniqueConstraint("application_id", "idempotency_key", name="uq_workflow_app_idempotency"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"), nullable=False)
    kind: Mapped[str] = mapped_column(String(80), nullable=False)
    mode: Mapped[str] = mapped_column(String(32), default="semi_autonomous", nullable=False)
    status: Mapped[str] = mapped_column(String(32), default=WorkflowStatus.QUEUED, nullable=False)
    current_step: Mapped[str | None] = mapped_column(String(80))
    idempotency_key: Mapped[str] = mapped_column(String(160), nullable=False)
    request_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    attempt_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )
    application: Mapped[Application] = relationship(back_populates="workflows")
    steps: Mapped[list["WorkflowStep"]] = relationship(
        back_populates="run",
        cascade="all, delete-orphan",
        order_by="(WorkflowStep.order_index, WorkflowStep.id)",
    )
    approvals: Mapped[list["Approval"]] = relationship(
        back_populates="run", cascade="all, delete-orphan"
    )
    events: Mapped[list["WorkflowEvent"]] = relationship(
        back_populates="run", cascade="all, delete-orphan"
    )


class WorkflowStep(Base):
    __tablename__ = "workflow_steps"
    __table_args__ = (UniqueConstraint("workflow_id", "name", name="uq_workflow_step_name"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    workflow_id: Mapped[str] = mapped_column(ForeignKey("workflow_runs.id"), nullable=False)
    order_index: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="pending", nullable=False)
    output: Mapped[dict | None] = mapped_column(JSON)
    error: Mapped[str | None] = mapped_column(Text)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    run: Mapped[WorkflowRun] = relationship(back_populates="steps")


class Approval(Base):
    __tablename__ = "approvals"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    workflow_id: Mapped[str] = mapped_column(ForeignKey("workflow_runs.id"), nullable=False)
    kind: Mapped[str] = mapped_column(String(80), nullable=False)
    status: Mapped[str] = mapped_column(String(24), default="pending", nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    decided_by: Mapped[str | None] = mapped_column(String(120))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    run: Mapped[WorkflowRun] = relationship(back_populates="approvals")


class WorkflowEvent(Base):
    __tablename__ = "workflow_events"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    workflow_id: Mapped[str] = mapped_column(ForeignKey("workflow_runs.id"), nullable=False)
    event_type: Mapped[str] = mapped_column(String(80), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    details: Mapped[dict | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    run: Mapped[WorkflowRun] = relationship(back_populates="events")


class RepositoryConnection(Base):
    __tablename__ = "repository_connections"
    __table_args__ = (UniqueConstraint("application_id", name="uq_repository_application"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"), nullable=False)
    owner: Mapped[str] = mapped_column(String(100), nullable=False)
    repository: Mapped[str] = mapped_column(String(100), nullable=False)
    visibility: Mapped[str] = mapped_column(String(16), nullable=False)
    default_branch: Mapped[str] = mapped_column(String(255), nullable=False)
    repository_size_kb: Mapped[int] = mapped_column(Integer, nullable=False)
    connected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class AnalysisJob(Base):
    __tablename__ = "analysis_jobs"
    __table_args__ = (
        UniqueConstraint(
            "application_id", "commit_sha", "attempt_index", name="uq_analysis_attempt"
        ),
        Index(
            "uq_analysis_active_commit",
            "application_id",
            "commit_sha",
            unique=True,
            sqlite_where=text("status IN ('queued', 'running')"),
            postgresql_where=text("status IN ('queued', 'running')"),
        ),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"), nullable=False)
    repository_connection_id: Mapped[str] = mapped_column(
        ForeignKey("repository_connections.id"), nullable=False
    )
    branch: Mapped[str] = mapped_column(String(255), nullable=False)
    commit_sha: Mapped[str] = mapped_column(String(40), nullable=False)
    attempt_index: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="queued")
    progress: Mapped[str] = mapped_column(String(255), nullable=False, default="Queued")
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )
    analyzer_version: Mapped[str] = mapped_column(String(32), nullable=False, default="2.1.0")
    force_reanalysis: Mapped[bool] = mapped_column(default=False, nullable=False)
    worker_id: Mapped[str | None] = mapped_column(String(36))
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deadline_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancel_requested: Mapped[bool] = mapped_column(default=False, nullable=False)


class AnalysisReport(Base):
    __tablename__ = "analysis_reports"
    __table_args__ = (
        Index("ix_analysis_report_cache", "application_id", "commit_sha", "analyzer_version"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    job_id: Mapped[str] = mapped_column(ForeignKey("analysis_jobs.id"), unique=True, nullable=False)
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"), nullable=False)
    commit_sha: Mapped[str] = mapped_column(String(40), nullable=False)
    summary: Mapped[dict] = mapped_column(JSON, nullable=False)
    analyzer_version: Mapped[str] = mapped_column(String(32), nullable=False, default="2.1.0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class BuildJob(Base):
    __tablename__ = "build_jobs"
    __table_args__ = (
        UniqueConstraint(
            "application_id",
            "commit_sha",
            "module_path",
            "variant",
            "build_type",
            "attempt_index",
            name="uq_build_attempt",
        ),
        Index(
            "uq_build_active_commit",
            "application_id",
            "commit_sha",
            "module_path",
            "variant",
            "build_type",
            unique=True,
            sqlite_where=text("status IN ('queued', 'running')"),
            postgresql_where=text("status IN ('queued', 'running')"),
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"), nullable=False)
    repository_connection_id: Mapped[str] = mapped_column(
        ForeignKey("repository_connections.id"), nullable=False
    )
    branch: Mapped[str] = mapped_column(String(255), nullable=False)
    commit_sha: Mapped[str] = mapped_column(String(40), nullable=False)
    module_path: Mapped[str] = mapped_column(String(512), nullable=False, default=":")
    variant: Mapped[str] = mapped_column(String(128), nullable=False)
    build_type: Mapped[str] = mapped_column(String(24), nullable=False)
    sign_release: Mapped[bool] = mapped_column(default=False, nullable=False)
    signing_profile_id: Mapped[str | None] = mapped_column(ForeignKey("signing_profiles.id"))
    attempt_index: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="queued")
    progress: Mapped[str] = mapped_column(String(255), nullable=False, default="Queued")
    error_category: Mapped[str | None] = mapped_column(String(64))
    error: Mapped[str | None] = mapped_column(Text)
    environment: Mapped[dict | None] = mapped_column(JSON)
    log: Mapped[str] = mapped_column(Text, nullable=False, default="")
    worker_id: Mapped[str | None] = mapped_column(String(36))
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deadline_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancel_requested: Mapped[bool] = mapped_column(default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )


class BuildArtifact(Base):
    __tablename__ = "build_artifacts"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    job_id: Mapped[str] = mapped_column(ForeignKey("build_jobs.id"), nullable=False)
    artifact_type: Mapped[str] = mapped_column(String(16), nullable=False)
    relative_path: Mapped[str] = mapped_column(String(1024), nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    signed: Mapped[bool] = mapped_column(default=False, nullable=False)
    validation: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class SigningProfile(Base):
    __tablename__ = "signing_profiles"
    __table_args__ = (
        UniqueConstraint("application_id", "name", name="uq_signing_profile_app_name"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"), nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    keystore_path: Mapped[str | None] = mapped_column(String(1024))
    key_alias: Mapped[str] = mapped_column(String(255), nullable=False)
    store_password_env: Mapped[str] = mapped_column(String(128), nullable=False)
    key_password_env: Mapped[str] = mapped_column(String(128), nullable=False)
    certificate_sha256: Mapped[str | None] = mapped_column(String(64))
    expected_upload_certificate_sha256: Mapped[str | None] = mapped_column(String(64))
    test_only: Mapped[bool] = mapped_column(default=True, nullable=False)
    key_generation_approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    key_generation_approved_by: Mapped[str | None] = mapped_column(String(120))
    production_approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    production_approved_by: Mapped[str | None] = mapped_column(String(120))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class EvidenceRecord(Base):
    __tablename__ = "evidence_records"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    report_id: Mapped[str] = mapped_column(ForeignKey("analysis_reports.id"), nullable=False)
    category: Mapped[str] = mapped_column(String(64), nullable=False)
    detected_value: Mapped[str] = mapped_column(Text, nullable=False)
    source_file: Mapped[str] = mapped_column(String(1024), nullable=False)
    source_line: Mapped[int | None] = mapped_column(Integer)
    evidence: Mapped[str] = mapped_column(Text, nullable=False)
    confidence: Mapped[str] = mapped_column(String(16), nullable=False)
    verification_status: Mapped[str] = mapped_column(String(16), nullable=False)
    recommended_action: Mapped[str] = mapped_column(Text, nullable=False)


class DetectedDependency(Base):
    __tablename__ = "detected_dependencies"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    report_id: Mapped[str] = mapped_column(ForeignKey("analysis_reports.id"), nullable=False)
    coordinate: Mapped[str] = mapped_column(String(500), nullable=False)
    source_file: Mapped[str] = mapped_column(String(1024), nullable=False)
    source_line: Mapped[int | None] = mapped_column(Integer)
    evidence: Mapped[str] = mapped_column(Text, nullable=False)
    category: Mapped[str] = mapped_column(String(64), nullable=False)
    confidence: Mapped[str] = mapped_column(String(16), nullable=False)
    verification_status: Mapped[str] = mapped_column(String(16), nullable=False, default="verified")


class DetectedPermission(Base):
    __tablename__ = "detected_permissions"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    report_id: Mapped[str] = mapped_column(ForeignKey("analysis_reports.id"), nullable=False)
    permission: Mapped[str] = mapped_column(String(255), nullable=False)
    source_file: Mapped[str] = mapped_column(String(1024), nullable=False)
    source_line: Mapped[int | None] = mapped_column(Integer)
    confidence: Mapped[str] = mapped_column(String(16), nullable=False)
    verification_status: Mapped[str] = mapped_column(String(16), nullable=False, default="verified")


class ComplianceFinding(Base):
    __tablename__ = "compliance_findings"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    report_id: Mapped[str] = mapped_column(ForeignKey("analysis_reports.id"), nullable=False)
    category: Mapped[str] = mapped_column(String(64), nullable=False)
    detected_value: Mapped[str] = mapped_column(Text, nullable=False)
    source_file: Mapped[str] = mapped_column(String(1024), nullable=False)
    source_line: Mapped[int | None] = mapped_column(Integer)
    evidence: Mapped[str] = mapped_column(Text, nullable=False)
    confidence: Mapped[str] = mapped_column(String(16), nullable=False)
    verification_status: Mapped[str] = mapped_column(String(16), nullable=False)
    recommended_action: Mapped[str] = mapped_column(Text, nullable=False)


class GameProfile(Base):
    __tablename__ = "game_profiles"
    __table_args__ = (UniqueConstraint("application_id", name="uq_game_profile_application"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"), nullable=False)
    source_commit_sha: Mapped[str | None] = mapped_column(String(40))
    analysis_report_id: Mapped[str | None] = mapped_column(ForeignKey("analysis_reports.id"))
    facts: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )


class ConfirmedApplicationFeature(Base):
    __tablename__ = "confirmed_application_features"
    __table_args__ = (UniqueConstraint("profile_id", "feature_key", name="uq_profile_feature"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    profile_id: Mapped[str] = mapped_column(ForeignKey("game_profiles.id"), nullable=False)
    feature_key: Mapped[str] = mapped_column(String(100), nullable=False)
    value: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    evidence: Mapped[str | None] = mapped_column(Text)
    confirmed_by: Mapped[str | None] = mapped_column(String(120))
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class StoreListingDraft(Base):
    __tablename__ = "store_listing_drafts"
    __table_args__ = (Index("ix_listing_draft_application", "application_id", "updated_at"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"), nullable=False)
    profile_id: Mapped[str] = mapped_column(ForeignKey("game_profiles.id"), nullable=False)
    source_commit_sha: Mapped[str | None] = mapped_column(String(40))
    analysis_report_id: Mapped[str | None] = mapped_column(ForeignKey("analysis_reports.id"))
    model: Mapped[str] = mapped_column(String(100), nullable=False)
    prompt_version: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="draft")
    next_version_number: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )


class StoreListingVersion(Base):
    __tablename__ = "store_listing_versions"
    __table_args__ = (UniqueConstraint("draft_id", "version_number", name="uq_listing_version"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    draft_id: Mapped[str] = mapped_column(ForeignKey("store_listing_drafts.id"), nullable=False)
    job_id: Mapped[str | None] = mapped_column(ForeignKey("ai_generation_jobs.id"))
    version_number: Mapped[int] = mapped_column(Integer, nullable=False)
    locale: Mapped[str] = mapped_column(String(16), nullable=False)
    content: Mapped[dict] = mapped_column(JSON, nullable=False)
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"), nullable=False)
    source_commit_sha: Mapped[str | None] = mapped_column(String(40))
    analysis_report_id: Mapped[str | None] = mapped_column(ForeignKey("analysis_reports.id"))
    confirmed_facts_snapshot: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    provider_facts_snapshot: Mapped[dict | None] = mapped_column(JSON)
    provider: Mapped[str] = mapped_column(String(32), nullable=False, default="mock")
    model: Mapped[str] = mapped_column(String(100), nullable=False, default="mock")
    prompt_version: Mapped[str] = mapped_column(String(32), nullable=False, default="1.0")
    content_sha256: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    provenance_verified: Mapped[bool] = mapped_column(default=False, nullable=False)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    approved_by: Mapped[str | None] = mapped_column(String(120))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class StoreListingLocalization(Base):
    __tablename__ = "store_listing_localizations"
    __table_args__ = (UniqueConstraint("version_id", "locale", name="uq_listing_localization"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    version_id: Mapped[str] = mapped_column(ForeignKey("store_listing_versions.id"), nullable=False)
    locale: Mapped[str] = mapped_column(String(16), nullable=False)
    content: Mapped[dict] = mapped_column(JSON, nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="draft")


class AIGenerationJob(Base):
    __tablename__ = "ai_generation_jobs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"), nullable=False)
    profile_id: Mapped[str] = mapped_column(ForeignKey("game_profiles.id"), nullable=False)
    source_commit_sha: Mapped[str | None] = mapped_column(String(40))
    analysis_report_id: Mapped[str | None] = mapped_column(ForeignKey("analysis_reports.id"))
    model: Mapped[str] = mapped_column(String(100), nullable=False)
    mode: Mapped[str] = mapped_column(String(16), nullable=False)
    prompt_version: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="queued")
    input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cost_usd: Mapped[float] = mapped_column(default=0.0, nullable=False)
    cost_is_estimate: Mapped[bool] = mapped_column(default=False, nullable=False)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), unique=True)
    request_fingerprint: Mapped[str | None] = mapped_column(String(64))
    reservation_usd: Mapped[float] = mapped_column(default=0.0, nullable=False)
    reservation_month: Mapped[str | None] = mapped_column(String(7))
    reservation_owner: Mapped[str | None] = mapped_column(String(36))
    reservation_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    usage_reported: Mapped[bool] = mapped_column(default=False, nullable=False)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AIUsageRecord(Base):
    __tablename__ = "ai_usage_records"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    job_id: Mapped[str] = mapped_column(
        ForeignKey("ai_generation_jobs.id"), unique=True, nullable=False
    )
    month: Mapped[str] = mapped_column(String(7), nullable=False, index=True)
    model: Mapped[str] = mapped_column(String(100), nullable=False)
    input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cost_usd: Mapped[float] = mapped_column(nullable=False, default=0.0)
    cost_is_estimate: Mapped[bool] = mapped_column(nullable=False, default=False)
    mode: Mapped[str] = mapped_column(String(16), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class AIUsageMonth(Base):
    __tablename__ = "ai_usage_months"

    month: Mapped[str] = mapped_column(String(7), primary_key=True)
    reserved_usd: Mapped[float] = mapped_column(nullable=False, default=0.0)
    spent_usd: Mapped[float] = mapped_column(nullable=False, default=0.0)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )


class ListingValidationFinding(Base):
    __tablename__ = "listing_validation_findings"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    version_id: Mapped[str] = mapped_column(ForeignKey("store_listing_versions.id"), nullable=False)
    severity: Mapped[str] = mapped_column(String(16), nullable=False)
    code: Mapped[str] = mapped_column(String(64), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    field_name: Mapped[str | None] = mapped_column(String(64))


class StoreListingApproval(Base):
    __tablename__ = "store_listing_approvals"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    version_id: Mapped[str] = mapped_column(
        ForeignKey("store_listing_versions.id"), unique=True, nullable=False
    )
    approved_by: Mapped[str] = mapped_column(String(120), nullable=False)
    approved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    content_sha256: Mapped[str] = mapped_column(String(64), nullable=False, default="")


class EmulatorProfile(Base):
    __tablename__ = "emulator_profiles"
    __table_args__ = (UniqueConstraint("adb_serial", name="uq_emulator_adb_serial"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    adb_serial: Mapped[str] = mapped_column(String(120), nullable=False)
    disposable: Mapped[bool] = mapped_column(default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class ScreenshotScenario(Base):
    __tablename__ = "screenshot_scenarios"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"), nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    actions: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class CaptureJob(Base):
    __tablename__ = "capture_jobs"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"), nullable=False)
    artifact_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    source_commit_sha: Mapped[str] = mapped_column(String(40), nullable=False)
    device_profile: Mapped[dict] = mapped_column(JSON, nullable=False)
    scenario_id: Mapped[str] = mapped_column(ForeignKey("screenshot_scenarios.id"), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="queued")
    device_serial: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    worker_id: Mapped[str | None] = mapped_column(String(36))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deadline_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_code: Mapped[str | None] = mapped_column(String(64))
    cancel_requested: Mapped[bool] = mapped_column(default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class CaptureDeviceLease(Base):
    __tablename__ = "capture_device_leases"
    __table_args__ = (UniqueConstraint("device_serial", name="uq_capture_device_lease_serial"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    device_serial: Mapped[str] = mapped_column(String(255), nullable=False)
    capture_job_id: Mapped[str] = mapped_column(
        ForeignKey("capture_jobs.id"), nullable=False, unique=True
    )
    lease_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class CreativeTemplate(Base):
    __tablename__ = "creative_templates"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    name: Mapped[str] = mapped_column(String(120), unique=True, nullable=False)
    configuration: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)


class AssetGenerationJob(Base):
    __tablename__ = "asset_generation_jobs"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="completed")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class AssetVersion(Base):
    __tablename__ = "asset_versions"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"), nullable=False)
    job_id: Mapped[str | None] = mapped_column(ForeignKey("asset_generation_jobs.id"))
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    relative_path: Mapped[str] = mapped_column(String(1024), nullable=False, unique=True)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    provenance: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    approved_sha256: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class AssetValidationFinding(Base):
    __tablename__ = "asset_validation_findings"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    asset_version_id: Mapped[str] = mapped_column(ForeignKey("asset_versions.id"), nullable=False)
    code: Mapped[str] = mapped_column(String(64), nullable=False)
    severity: Mapped[str] = mapped_column(String(16), nullable=False)
    details: Mapped[str] = mapped_column(Text, nullable=False)


class AssetApproval(Base):
    __tablename__ = "asset_approvals"
    __table_args__ = (UniqueConstraint("asset_version_id", name="uq_asset_approval_version"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    asset_version_id: Mapped[str] = mapped_column(ForeignKey("asset_versions.id"), nullable=False)
    approved_by: Mapped[str] = mapped_column(String(120), nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class ComplianceReport(Base):
    """Immutable evidence and questionnaire snapshot for one app/commit review."""

    __tablename__ = "compliance_reports"
    __table_args__ = (
        Index("ix_compliance_report_app_commit", "application_id", "commit_sha", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"), nullable=False)
    commit_sha: Mapped[str | None] = mapped_column(String(40))
    build_artifact_sha256: Mapped[str | None] = mapped_column(String(64))
    analysis_report_id: Mapped[str | None] = mapped_column(ForeignKey("analysis_reports.id"))
    confirmed_facts_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    evidence_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    readiness: Mapped[str] = mapped_column(String(40), nullable=False, default="not_started")
    readiness_details: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    created_by: Mapped[str] = mapped_column(String(120), nullable=False)


class PolicySource(Base):
    __tablename__ = "policy_sources"
    __table_args__ = (UniqueConstraint("url", "retrieved_date", name="uq_policy_source_retrieval"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    url: Mapped[str] = mapped_column(String(1000), nullable=False)
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    retrieved_date: Mapped[str | None] = mapped_column(String(10))
    reference_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="referenced_only"
    )
    referenced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    policy_version: Mapped[str | None] = mapped_column(String(100))
    summary: Mapped[str] = mapped_column(Text, nullable=False)


class ComplianceChildRecord:
    """Shared columns for separately persisted questionnaire and disclosure records."""

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    payload: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="draft")
    updated_by: Mapped[str] = mapped_column(String(120), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )


class ComplianceEvidenceSnapshot(Base):
    __tablename__ = "compliance_evidence_snapshots"
    __table_args__ = (Index("ix_compliance_evidence_report", "report_id"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    report_id: Mapped[str] = mapped_column(ForeignKey("compliance_reports.id"), nullable=False)
    category: Mapped[str] = mapped_column(String(64), nullable=False)
    value: Mapped[str] = mapped_column(Text, nullable=False)
    source_file: Mapped[str | None] = mapped_column(String(1024))
    evidence: Mapped[str] = mapped_column(Text, nullable=False)
    confidence: Mapped[str] = mapped_column(String(16), nullable=False)
    verification_status: Mapped[str] = mapped_column(String(24), nullable=False)


class ComplianceFindingRecord(Base):
    __tablename__ = "compliance_finding_records"
    __table_args__ = (Index("ix_compliance_finding_report", "report_id"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    report_id: Mapped[str] = mapped_column(ForeignKey("compliance_reports.id"), nullable=False)
    code: Mapped[str] = mapped_column(String(64), nullable=False)
    severity: Mapped[str] = mapped_column(String(16), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    evidence: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)


class DeveloperConfirmation(Base):
    __tablename__ = "developer_confirmations"
    __table_args__ = (
        UniqueConstraint("report_id", "fact_key", name="uq_compliance_confirmation_fact"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    report_id: Mapped[str] = mapped_column(ForeignKey("compliance_reports.id"), nullable=False)
    fact_key: Mapped[str] = mapped_column(String(120), nullable=False)
    value: Mapped[dict] = mapped_column(JSON, nullable=False)
    confirmed_by: Mapped[str] = mapped_column(String(120), nullable=False)
    confirmed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class ComplianceApproval(Base):
    __tablename__ = "compliance_approvals"
    __table_args__ = (UniqueConstraint("report_id", name="uq_compliance_approval_report"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    report_id: Mapped[str] = mapped_column(ForeignKey("compliance_reports.id"), nullable=False)
    evidence_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    approved_by: Mapped[str] = mapped_column(String(120), nullable=False)
    approved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class DataSafetyDraft(Base, ComplianceChildRecord):
    __tablename__ = "data_safety_drafts"
    __table_args__ = (UniqueConstraint("report_id", name="uq_data_safety_report"),)
    report_id: Mapped[str] = mapped_column(ForeignKey("compliance_reports.id"), nullable=False)


class PrivacyPolicyVersion(Base, ComplianceChildRecord):
    __tablename__ = "privacy_policy_versions"
    __table_args__ = (
        UniqueConstraint("report_id", "version_number", name="uq_privacy_policy_version"),
    )
    report_id: Mapped[str] = mapped_column(ForeignKey("compliance_reports.id"), nullable=False)
    version_number: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    content_markdown: Mapped[str] = mapped_column(Text, nullable=False, default="")


class TargetAudienceQuestionnaire(Base, ComplianceChildRecord):
    __tablename__ = "target_audience_questionnaires"
    __table_args__ = (UniqueConstraint("report_id", name="uq_target_audience_report"),)
    report_id: Mapped[str] = mapped_column(ForeignKey("compliance_reports.id"), nullable=False)


class ContentRatingDraft(Base, ComplianceChildRecord):
    __tablename__ = "content_rating_drafts"
    __table_args__ = (UniqueConstraint("report_id", name="uq_content_rating_report"),)
    report_id: Mapped[str] = mapped_column(ForeignKey("compliance_reports.id"), nullable=False)


class AppAccessDeclaration(Base, ComplianceChildRecord):
    __tablename__ = "app_access_declarations"
    __table_args__ = (UniqueConstraint("report_id", name="uq_app_access_report"),)
    report_id: Mapped[str] = mapped_column(ForeignKey("compliance_reports.id"), nullable=False)


class SdkDisclosureRecord(Base, ComplianceChildRecord):
    __tablename__ = "sdk_disclosure_records"
    __table_args__ = (UniqueConstraint("report_id", "sdk_name", name="uq_sdk_disclosure"),)
    report_id: Mapped[str] = mapped_column(ForeignKey("compliance_reports.id"), nullable=False)
    sdk_name: Mapped[str] = mapped_column(String(200), nullable=False)


class DataCollectionDeclaration(Base, ComplianceChildRecord):
    __tablename__ = "data_collection_declarations"
    __table_args__ = (
        UniqueConstraint("report_id", "data_category", name="uq_data_collection_declaration"),
    )
    report_id: Mapped[str] = mapped_column(ForeignKey("compliance_reports.id"), nullable=False)
    data_category: Mapped[str] = mapped_column(String(100), nullable=False)


class GooglePlayConnection(Base):
    """App-scoped connection metadata; credential values are never persisted here."""

    __tablename__ = "google_play_connections"
    __table_args__ = (UniqueConstraint("application_id", name="uq_google_play_connection_app"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"), nullable=False)
    mode: Mapped[str] = mapped_column(String(16), nullable=False, default="mock")
    package_name: Mapped[str] = mapped_column(String(255), nullable=False)
    credential_reference: Mapped[str | None] = mapped_column(String(255))
    credential_identity_hash: Mapped[str | None] = mapped_column(String(64))
    approved_credential_identity_hash: Mapped[str | None] = mapped_column(String(64))
    active_edit_job_id: Mapped[str | None] = mapped_column(String(36))
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="not_checked")
    connection_approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    connection_approval_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    connection_approved_by: Mapped[str | None] = mapped_column(String(120))
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error_code: Mapped[str | None] = mapped_column(String(64))
    credential_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )


class ReleaseManifest(Base):
    __tablename__ = "release_manifests"
    __table_args__ = (
        UniqueConstraint("application_id", "fingerprint", name="uq_release_manifest_fingerprint"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"), nullable=False)
    artifact_id: Mapped[str] = mapped_column(ForeignKey("build_artifacts.id"), nullable=False)
    analysis_report_id: Mapped[str] = mapped_column(
        ForeignKey("analysis_reports.id"), nullable=False
    )
    listing_version_id: Mapped[str] = mapped_column(
        ForeignKey("store_listing_versions.id"), nullable=False
    )
    compliance_report_id: Mapped[str] = mapped_column(
        ForeignKey("compliance_reports.id"), nullable=False
    )
    commit_sha: Mapped[str] = mapped_column(String(40), nullable=False)
    package_name: Mapped[str] = mapped_column(String(255), nullable=False)
    version_code: Mapped[int] = mapped_column(Integer, nullable=False)
    version_name: Mapped[str] = mapped_column(String(120), nullable=False)
    artifact_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    certificate_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    creative_asset_ids: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    track: Mapped[str] = mapped_column(String(80), nullable=False)
    release_notes: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    intended_status: Mapped[str] = mapped_column(String(32), nullable=False)
    execution_mode: Mapped[str] = mapped_column(String(16), nullable=False, default="mock")
    credential_identity_hash: Mapped[str | None] = mapped_column(String(64))
    required_operations: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    excluded_operations: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    manifest: Mapped[dict] = mapped_column(JSON, nullable=False)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    approved_by: Mapped[str | None] = mapped_column(String(120))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class PublishingJob(Base):
    __tablename__ = "publishing_jobs"
    __table_args__ = (
        UniqueConstraint(
            "application_id", "idempotency_key", name="uq_publishing_job_app_idempotency"
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"), nullable=False)
    manifest_id: Mapped[str] = mapped_column(ForeignKey("release_manifests.id"), nullable=False)
    mode: Mapped[str] = mapped_column(String(16), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    operation: Mapped[str] = mapped_column(String(64), nullable=False, default="prepare")
    operation_payload: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    state: Mapped[str] = mapped_column(String(32), nullable=False, default="prepared")
    progress: Mapped[str] = mapped_column(String(255), nullable=False, default="Prepared locally")
    worker_id: Mapped[str | None] = mapped_column(String(36))
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease_generation: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    deadline_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancel_requested: Mapped[bool] = mapped_column(default=False, nullable=False)
    error_code: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )


class PlayEditSession(Base):
    __tablename__ = "play_edit_sessions"
    __table_args__ = (
        UniqueConstraint("application_id", "edit_id", name="uq_play_edit_app_external_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"), nullable=False)
    job_id: Mapped[str] = mapped_column(ForeignKey("publishing_jobs.id"), nullable=False)
    package_name: Mapped[str] = mapped_column(String(255), nullable=False)
    edit_id: Mapped[str] = mapped_column(String(255), nullable=False)
    mode: Mapped[str] = mapped_column(String(16), nullable=False, default="mock")
    credential_identity_hash: Mapped[str | None] = mapped_column(String(64))
    active_operation_job_id: Mapped[str | None] = mapped_column(String(36))
    state: Mapped[str] = mapped_column(String(32), nullable=False, default="open")
    content_fingerprint: Mapped[str | None] = mapped_column(String(64))
    validated_fingerprint: Mapped[str | None] = mapped_column(String(64))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_reconciled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class BundleUploadRecord(Base):
    __tablename__ = "bundle_upload_records"
    __table_args__ = (
        UniqueConstraint("edit_session_id", "artifact_sha256", name="uq_bundle_upload_edit_sha"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    edit_session_id: Mapped[str] = mapped_column(
        ForeignKey("play_edit_sessions.id"), nullable=False
    )
    artifact_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    version_code: Mapped[int] = mapped_column(Integer, nullable=False)
    state: Mapped[str] = mapped_column(String(32), nullable=False, default="pending")
    external_sha256: Mapped[str | None] = mapped_column(String(64))
    external_sha1: Mapped[str | None] = mapped_column(String(40))
    error_code: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class ListingSyncRecord(Base):
    __tablename__ = "listing_sync_records"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    edit_session_id: Mapped[str] = mapped_column(
        ForeignKey("play_edit_sessions.id"), nullable=False
    )
    listing_version_id: Mapped[str] = mapped_column(
        ForeignKey("store_listing_versions.id"), nullable=False
    )
    locale: Mapped[str] = mapped_column(String(16), nullable=False)
    before_snapshot: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    after_snapshot: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    state: Mapped[str] = mapped_column(String(32), nullable=False, default="preview")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class ImageUploadRecord(Base):
    __tablename__ = "image_upload_records"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    edit_session_id: Mapped[str] = mapped_column(
        ForeignKey("play_edit_sessions.id"), nullable=False
    )
    asset_version_id: Mapped[str] = mapped_column(ForeignKey("asset_versions.id"), nullable=False)
    locale: Mapped[str] = mapped_column(String(16), nullable=False)
    image_type: Mapped[str] = mapped_column(String(32), nullable=False)
    ordering_index: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    before_snapshot: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    after_snapshot: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    external_response: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    state: Mapped[str] = mapped_column(String(32), nullable=False, default="preview")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class TrackSnapshot(Base):
    __tablename__ = "track_snapshots"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"), nullable=False)
    edit_session_id: Mapped[str] = mapped_column(
        ForeignKey("play_edit_sessions.id"), nullable=False
    )
    track_id: Mapped[str] = mapped_column(String(120), nullable=False)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class PublishingApproval(Base):
    __tablename__ = "publishing_approvals"
    __table_args__ = (
        UniqueConstraint(
            "manifest_id", "action", "fingerprint", name="uq_publishing_approval_action_fingerprint"
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"), nullable=False)
    manifest_id: Mapped[str] = mapped_column(ForeignKey("release_manifests.id"), nullable=False)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    execution_mode: Mapped[str] = mapped_column(String(16), nullable=False, default="mock")
    credential_identity_hash: Mapped[str | None] = mapped_column(String(64))
    operation_payload_fingerprint: Mapped[str] = mapped_column(
        String(64), nullable=False, default=""
    )
    destination_track: Mapped[str] = mapped_column(String(80), nullable=False, default="")
    edit_session_id: Mapped[str | None] = mapped_column(String(36))
    preview_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    developer_authorized: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    external_change_preview: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Single use: set atomically when a job is enqueued under this approval.
    consumed_by_job_id: Mapped[str | None] = mapped_column(String(36))
    approved_by: Mapped[str] = mapped_column(String(120), nullable=False)
    approved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class ExternalOperationAttempt(Base):
    __tablename__ = "external_operation_attempts"
    __table_args__ = (
        UniqueConstraint(
            "application_id", "idempotency_key", name="uq_external_operation_app_idempotency"
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"), nullable=False)
    job_id: Mapped[str] = mapped_column(ForeignKey("publishing_jobs.id"), nullable=False)
    operation: Mapped[str] = mapped_column(String(64), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    request_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    state: Mapped[str] = mapped_column(String(32), nullable=False, default="started")
    response_summary: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    error_code: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class SanitizedAuditLog(Base):
    __tablename__ = "sanitized_audit_logs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"), nullable=False)
    actor: Mapped[str] = mapped_column(String(120), nullable=False)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    state: Mapped[str] = mapped_column(String(32), nullable=False)
    fingerprint: Mapped[str | None] = mapped_column(String(64))
    details: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class GooglePlayPackageLock(Base):
    __tablename__ = "google_play_package_locks"
    __table_args__ = (
        UniqueConstraint(
            "package_name",
            "credential_identity_hash",
            name="uq_google_play_package_credential_lock",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    package_name: Mapped[str] = mapped_column(String(255), nullable=False)
    credential_identity_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    publishing_job_id: Mapped[str | None] = mapped_column(ForeignKey("publishing_jobs.id"))
    state: Mapped[str] = mapped_column(String(24), nullable=False, default="held")
    lease_generation: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )


class PlayConsolePackageLease(Base):
    """One package-wide lease shared by API and browser mutations."""

    __tablename__ = "play_console_package_leases"
    package_name: Mapped[str] = mapped_column(String(255), primary_key=True)
    owner_kind: Mapped[str] = mapped_column(String(24), nullable=False)
    owner_id: Mapped[str] = mapped_column(String(36), nullable=False)
    state: Mapped[str] = mapped_column(String(24), nullable=False, default="held")
    account_identity_hash: Mapped[str | None] = mapped_column(String(64))
    acquired_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )


class BrowserProfile(Base):
    __tablename__ = "console_browser_profiles"
    __table_args__ = (
        UniqueConstraint("application_id", "name", name="uq_console_profile_app_name"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"), nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    profile_key: Mapped[str] = mapped_column(String(36), nullable=False, unique=True)
    selected_account_label: Mapped[str] = mapped_column(String(100), nullable=False)
    account_identity_hash: Mapped[str | None] = mapped_column(String(64))
    # "developer_confirmed" (typed by the developer) vs "independently_verified" (observed in-browser).
    account_identity_source: Mapped[str | None] = mapped_column(String(32))
    created_by: Mapped[str] = mapped_column(String(120), nullable=False)
    state: Mapped[str] = mapped_column(String(24), nullable=False, default="ready")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )


class BrowserSession(Base):
    __tablename__ = "console_browser_sessions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"), nullable=False)
    profile_id: Mapped[str] = mapped_column(
        ForeignKey("console_browser_profiles.id"), nullable=False
    )
    package_name: Mapped[str] = mapped_column(String(255), nullable=False)
    execution_mode: Mapped[str] = mapped_column(String(16), nullable=False)
    account_identity_hash: Mapped[str | None] = mapped_column(String(64))
    account_identity_source: Mapped[str | None] = mapped_column(String(32))
    account_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    observed_account_hash: Mapped[str | None] = mapped_column(String(64))
    observed_account_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    state: Mapped[str] = mapped_column(String(32), nullable=False, default="queued")
    browser_version: Mapped[str | None] = mapped_column(String(80))
    current_origin: Mapped[str | None] = mapped_column(String(255))
    worker_id: Mapped[str | None] = mapped_column(String(36))
    lease_generation: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    deadline_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_health_check_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error_code: Mapped[str | None] = mapped_column(String(64))
    cancel_requested: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_by: Mapped[str] = mapped_column(String(120), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class BrowserJob(Base):
    __tablename__ = "console_browser_jobs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"), nullable=False)
    session_id: Mapped[str] = mapped_column(
        ForeignKey("console_browser_sessions.id"), nullable=False
    )
    profile_id: Mapped[str] = mapped_column(
        ForeignKey("console_browser_profiles.id"), nullable=False
    )
    manifest_id: Mapped[str | None] = mapped_column(ForeignKey("release_manifests.id"))
    compliance_report_id: Mapped[str | None] = mapped_column(ForeignKey("compliance_reports.id"))
    package_name: Mapped[str] = mapped_column(String(255), nullable=False)
    workflow_type: Mapped[str] = mapped_column(String(40), nullable=False)
    execution_mode: Mapped[str] = mapped_column(String(16), nullable=False)
    account_identity_hash: Mapped[str | None] = mapped_column(String(64))
    action_plan: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    workflow_metadata: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    plan_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    # Console developer/app identity pinned at the first verified mutation.
    console_identity: Mapped[dict | None] = mapped_column(JSON)
    # Incremented by every manual intervention; approvals must match the current value.
    authorization_sequence: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_action_index: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    state: Mapped[str] = mapped_column(String(32), nullable=False, default="prepared")
    progress: Mapped[str] = mapped_column(String(500), nullable=False, default="Prepared locally")
    error_code: Mapped[str | None] = mapped_column(String(64))
    worker_id: Mapped[str | None] = mapped_column(String(36))
    lease_generation: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deadline_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    cancel_requested: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    approved_by: Mapped[str | None] = mapped_column(String(120))
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    approval_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_by: Mapped[str] = mapped_column(String(120), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )


class BrowserActionAttempt(Base):
    __tablename__ = "console_browser_action_attempts"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    job_id: Mapped[str] = mapped_column(ForeignKey("console_browser_jobs.id"), nullable=False)
    action_index: Mapped[int] = mapped_column(Integer, nullable=False)
    action_type: Mapped[str] = mapped_column(String(40), nullable=False)
    state: Mapped[str] = mapped_column(String(24), nullable=False)
    summary: Mapped[str] = mapped_column(String(500), nullable=False)
    evidence_id: Mapped[str | None] = mapped_column(String(36))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class BrowserPageEvidence(Base):
    __tablename__ = "console_browser_page_evidence"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"), nullable=False)
    session_id: Mapped[str] = mapped_column(
        ForeignKey("console_browser_sessions.id"), nullable=False
    )
    job_id: Mapped[str | None] = mapped_column(ForeignKey("console_browser_jobs.id"))
    origin: Mapped[str] = mapped_column(String(255), nullable=False)
    path: Mapped[str] = mapped_column(String(500), nullable=False)
    title_redacted: Mapped[str] = mapped_column(String(300), nullable=False)
    snapshot_redacted: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    screenshot_path: Mapped[str | None] = mapped_column(String(500))
    screenshot_sha256: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class ManualInterventionRequest(Base):
    __tablename__ = "console_manual_interventions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"), nullable=False)
    session_id: Mapped[str] = mapped_column(
        ForeignKey("console_browser_sessions.id"), nullable=False
    )
    job_id: Mapped[str | None] = mapped_column(ForeignKey("console_browser_jobs.id"))
    intervention_type: Mapped[str] = mapped_column(String(32), nullable=False)
    message: Mapped[str] = mapped_column(String(500), nullable=False)
    state: Mapped[str] = mapped_column(String(24), nullable=False, default="pending")
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    resolved_by: Mapped[str | None] = mapped_column(String(120))
    decision: Mapped[str | None] = mapped_column(String(32))


class BrowserApproval(Base):
    __tablename__ = "console_browser_approvals"
    __table_args__ = (
        UniqueConstraint("job_id", "plan_fingerprint", name="uq_browser_approval_plan"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    job_id: Mapped[str] = mapped_column(ForeignKey("console_browser_jobs.id"), nullable=False)
    manifest_id: Mapped[str | None] = mapped_column(ForeignKey("release_manifests.id"))
    compliance_report_id: Mapped[str | None] = mapped_column(ForeignKey("compliance_reports.id"))
    plan_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    package_name: Mapped[str] = mapped_column(String(255), nullable=False)
    execution_mode: Mapped[str] = mapped_column(String(16), nullable=False)
    account_identity_hash: Mapped[str | None] = mapped_column(String(64))
    approved_by: Mapped[str] = mapped_column(String(120), nullable=False)
    developer_authorized: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    authorized_sequence: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ReconciliationRecord(Base):
    __tablename__ = "play_reconciliation_records"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"), nullable=False)
    manifest_id: Mapped[str | None] = mapped_column(ForeignKey("release_manifests.id"))
    source_job_id: Mapped[str | None] = mapped_column(ForeignKey("publishing_jobs.id"))
    browser_job_id: Mapped[str | None] = mapped_column(ForeignKey("console_browser_jobs.id"))
    package_name: Mapped[str] = mapped_column(String(255), nullable=False)
    manifest_fingerprint: Mapped[str | None] = mapped_column(String(64))
    plan_fingerprint: Mapped[str | None] = mapped_column(String(64))
    observed_track: Mapped[str | None] = mapped_column(String(80))
    observed_version_code: Mapped[int | None] = mapped_column(Integer)
    observed_status: Mapped[str] = mapped_column(String(32), nullable=False)
    evidence_note: Mapped[str] = mapped_column(String(2000), nullable=False)
    evidence_ids: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    developer_confirmed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    lock_released: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    confirmed_by: Mapped[str] = mapped_column(String(120), nullable=False)
    confirmed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class PlayTestingStatus(Base):
    __tablename__ = "play_testing_status"
    __table_args__ = (UniqueConstraint("application_id", name="uq_play_testing_status_app"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"), nullable=False)
    account_type: Mapped[str] = mapped_column(String(24), nullable=False, default="unknown")
    account_created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    account_requirement: Mapped[str] = mapped_column(String(32), nullable=False, default="unknown")
    internal_test_status: Mapped[str] = mapped_column(String(24), nullable=False, default="unknown")
    closed_test_status: Mapped[str] = mapped_column(String(24), nullable=False, default="unknown")
    verified_tester_count: Mapped[int | None] = mapped_column(Integer)
    continuous_opt_in_days: Mapped[int | None] = mapped_column(Integer)
    production_access_status: Mapped[str] = mapped_column(
        String(24), nullable=False, default="unknown"
    )
    evidence_note: Mapped[str | None] = mapped_column(String(2000))
    official_source_url: Mapped[str] = mapped_column(String(500), nullable=False)
    source_checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    verified_by: Mapped[str | None] = mapped_column(String(120))
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


# ---------------------------------------------------------------------------
# Phase 9 orchestration. These records coordinate existing persistent services;
# they never replace the analysis, build, listing, asset, compliance, publishing
# or browser records that hold the actual evidence and approvals.
# ---------------------------------------------------------------------------

ORCHESTRATION_ACTIVE_RUN_STATES = (
    "draft",
    "queued",
    "running",
    "waiting_dependencies",
    "waiting_developer_input",
    "waiting_approval",
    "blocked",
    "unknown_external_outcome",
)
_ACTIVE_RUN_SQL = (
    "state IN ('draft','queued','running','waiting_dependencies',"
    "'waiting_developer_input','waiting_approval','blocked','unknown_external_outcome')"
)


class OrchestrationDefinition(Base):
    """Immutable, versioned snapshot of a workflow template's dependency graph."""

    __tablename__ = "orchestration_definitions"
    __table_args__ = (
        UniqueConstraint("template_key", "version", name="uq_orchestration_definition_version"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    template_key: Mapped[str] = mapped_column(String(80), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    description: Mapped[str] = mapped_column(String(1000), nullable=False)
    graph: Mapped[dict] = mapped_column(JSON, nullable=False)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class OrchestrationRun(Base):
    __tablename__ = "orchestration_runs"
    __table_args__ = (
        UniqueConstraint(
            "application_id", "idempotency_key", name="uq_orchestration_run_idempotency"
        ),
        Index(
            "uq_orchestration_active_template",
            "application_id",
            "template_key",
            unique=True,
            sqlite_where=text(_ACTIVE_RUN_SQL),
            postgresql_where=text(_ACTIVE_RUN_SQL),
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"), nullable=False)
    definition_id: Mapped[str] = mapped_column(
        ForeignKey("orchestration_definitions.id"), nullable=False
    )
    template_key: Mapped[str] = mapped_column(String(80), nullable=False)
    execution_mode: Mapped[str] = mapped_column(String(24), nullable=False)
    simulated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    state: Mapped[str] = mapped_column(String(32), nullable=False, default="queued")
    idempotency_key: Mapped[str] = mapped_column(String(160), nullable=False)
    # Immutable snapshot of the developer's selections; never edited after creation.
    input_snapshot: Mapped[dict] = mapped_column(JSON, nullable=False)
    input_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    commit_sha: Mapped[str | None] = mapped_column(String(40))
    readiness: Mapped[dict | None] = mapped_column(JSON)
    progress: Mapped[str] = mapped_column(String(500), nullable=False, default="Queued")
    error_code: Mapped[str | None] = mapped_column(String(64))
    cancel_requested: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    requested_by: Mapped[str] = mapped_column(String(120), nullable=False)
    deadline_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )


class OrchestrationStep(Base):
    __tablename__ = "orchestration_steps"
    __table_args__ = (
        UniqueConstraint("run_id", "step_key", name="uq_orchestration_step_key"),
        Index("ix_orchestration_steps_state", "state"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    run_id: Mapped[str] = mapped_column(ForeignKey("orchestration_runs.id"), nullable=False)
    step_key: Mapped[str] = mapped_column(String(80), nullable=False)
    agent_key: Mapped[str] = mapped_column(String(80), nullable=False)
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    order_index: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    optional: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    state: Mapped[str] = mapped_column(String(32), nullable=False, default="waiting_dependencies")
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    worker_id: Mapped[str | None] = mapped_column(String(36))
    lease_generation: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deadline_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    timeout_seconds: Mapped[int] = mapped_column(Integer, nullable=False, default=600)
    input_fingerprint: Mapped[str | None] = mapped_column(String(64))
    output_summary: Mapped[dict | None] = mapped_column(JSON)
    output_fingerprint: Mapped[str | None] = mapped_column(String(64))
    waiting_reason: Mapped[str | None] = mapped_column(String(500))
    missing_inputs: Mapped[list | None] = mapped_column(JSON)
    error_code: Mapped[str | None] = mapped_column(String(64))
    error_message: Mapped[str | None] = mapped_column(String(500))
    external_kind: Mapped[str | None] = mapped_column(String(40))
    external_id: Mapped[str | None] = mapped_column(String(64))
    invalidated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    invalidation_reason: Mapped[str | None] = mapped_column(String(300))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )


class OrchestrationStepDependency(Base):
    __tablename__ = "orchestration_step_dependencies"
    __table_args__ = (
        UniqueConstraint("step_id", "depends_on_step_id", name="uq_orchestration_dependency"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    run_id: Mapped[str] = mapped_column(ForeignKey("orchestration_runs.id"), nullable=False)
    step_id: Mapped[str] = mapped_column(ForeignKey("orchestration_steps.id"), nullable=False)
    depends_on_step_id: Mapped[str] = mapped_column(
        ForeignKey("orchestration_steps.id"), nullable=False
    )


class OrchestrationAgentExecution(Base):
    """One row per agent attempt; retries are additional rows with a higher attempt number."""

    __tablename__ = "orchestration_agent_executions"
    __table_args__ = (
        UniqueConstraint("step_id", "attempt_number", name="uq_orchestration_attempt"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    run_id: Mapped[str] = mapped_column(ForeignKey("orchestration_runs.id"), nullable=False)
    step_id: Mapped[str] = mapped_column(ForeignKey("orchestration_steps.id"), nullable=False)
    agent_key: Mapped[str] = mapped_column(String(80), nullable=False)
    attempt_number: Mapped[int] = mapped_column(Integer, nullable=False)
    worker_id: Mapped[str] = mapped_column(String(36), nullable=False)
    lease_generation: Mapped[int] = mapped_column(Integer, nullable=False)
    outcome: Mapped[str] = mapped_column(String(32), nullable=False, default="running")
    error_code: Mapped[str | None] = mapped_column(String(64))
    error_message: Mapped[str | None] = mapped_column(String(500))
    retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    simulated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    duration_ms: Mapped[int | None] = mapped_column(Integer)


class OrchestrationArtifactRef(Base):
    """Exact input/output reference (record id + checksum + commit) for a step."""

    __tablename__ = "orchestration_artifact_refs"
    __table_args__ = (Index("ix_orchestration_refs_run", "run_id"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    run_id: Mapped[str] = mapped_column(ForeignKey("orchestration_runs.id"), nullable=False)
    step_id: Mapped[str] = mapped_column(ForeignKey("orchestration_steps.id"), nullable=False)
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"), nullable=False)
    direction: Mapped[str] = mapped_column(String(8), nullable=False)
    ref_kind: Mapped[str] = mapped_column(String(40), nullable=False)
    ref_id: Mapped[str] = mapped_column(String(64), nullable=False)
    sha256: Mapped[str | None] = mapped_column(String(64))
    commit_sha: Mapped[str | None] = mapped_column(String(40))
    simulated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    valid: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    invalidation_reason: Mapped[str | None] = mapped_column(String(300))
    details: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class OrchestrationApprovalRequest(Base):
    """Approval-center entry.

    Delegated requests are satisfied only by the existing, independent approval record
    of the underlying service. A workflow approval never authorizes an external action.
    """

    __tablename__ = "orchestration_approval_requests"
    __table_args__ = (
        UniqueConstraint(
            "step_id", "approval_kind", "subject_id", name="uq_orchestration_approval_subject"
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    run_id: Mapped[str] = mapped_column(ForeignKey("orchestration_runs.id"), nullable=False)
    step_id: Mapped[str] = mapped_column(ForeignKey("orchestration_steps.id"), nullable=False)
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"), nullable=False)
    approval_kind: Mapped[str] = mapped_column(String(40), nullable=False)
    subject_kind: Mapped[str] = mapped_column(String(40), nullable=False)
    subject_id: Mapped[str] = mapped_column(String(64), nullable=False)
    subject_fingerprint: Mapped[str | None] = mapped_column(String(64))
    delegated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    resolution_path: Mapped[str | None] = mapped_column(String(300))
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    summary: Mapped[str] = mapped_column(String(500), nullable=False)
    details: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    resolved_by: Mapped[str | None] = mapped_column(String(120))


class OrchestrationEvent(Base):
    __tablename__ = "orchestration_events"
    __table_args__ = (Index("ix_orchestration_events_run", "run_id"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    run_id: Mapped[str] = mapped_column(ForeignKey("orchestration_runs.id"), nullable=False)
    step_id: Mapped[str | None] = mapped_column(ForeignKey("orchestration_steps.id"))
    event_type: Mapped[str] = mapped_column(String(60), nullable=False)
    message: Mapped[str] = mapped_column(String(500), nullable=False)
    details: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class OrchestrationResourceLock(Base):
    """Bounded resource slots (build slots, browser sessions, devices, packages)."""

    __tablename__ = "orchestration_resource_locks"

    resource_key: Mapped[str] = mapped_column(String(200), primary_key=True)
    resource_kind: Mapped[str] = mapped_column(String(40), nullable=False)
    owner_run_id: Mapped[str | None] = mapped_column(String(36))
    owner_step_id: Mapped[str | None] = mapped_column(String(36))
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="released")
    lease_generation: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )


class OrchestrationCostReservation(Base):
    """Workflow-level cost authorization for one specific paid operation.

    Budget reservation and settlement stay in the shared AI budget service
    (ai_usage_months / ai_generation_jobs); this row records which estimate the
    developer authorized and links to the generation that consumed it.
    """

    __tablename__ = "orchestration_cost_reservations"
    __table_args__ = (
        UniqueConstraint("step_id", "operation_key", name="uq_orchestration_cost_operation"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    run_id: Mapped[str] = mapped_column(ForeignKey("orchestration_runs.id"), nullable=False)
    step_id: Mapped[str] = mapped_column(ForeignKey("orchestration_steps.id"), nullable=False)
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"), nullable=False)
    operation_key: Mapped[str] = mapped_column(String(80), nullable=False)
    provider: Mapped[str] = mapped_column(String(40), nullable=False)
    model: Mapped[str] = mapped_column(String(100), nullable=False)
    estimated_usd: Mapped[float] = mapped_column(nullable=False, default=0.0)
    # The authorization covers exactly this commit, provider/model, input facts and ceiling.
    commit_sha: Mapped[str | None] = mapped_column(String(40))
    input_fingerprint: Mapped[str | None] = mapped_column(String(64))
    max_cost_usd: Mapped[float | None] = mapped_column()
    reported_usd: Mapped[float | None] = mapped_column()
    cost_is_estimate: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="requested")
    ai_generation_job_id: Mapped[str | None] = mapped_column(String(36))
    authorized_by: Mapped[str | None] = mapped_column(String(120))
    authorized_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class OrchestrationCheckpoint(Base):
    __tablename__ = "orchestration_checkpoints"
    __table_args__ = (
        UniqueConstraint("step_id", "sequence", name="uq_orchestration_checkpoint_sequence"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    run_id: Mapped[str] = mapped_column(ForeignKey("orchestration_runs.id"), nullable=False)
    step_id: Mapped[str] = mapped_column(ForeignKey("orchestration_steps.id"), nullable=False)
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    label: Mapped[str] = mapped_column(String(120), nullable=False)
    state_snapshot: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class AuthSession(Base):
    """Server-side, revocable session. Only a SHA-256 hash of the secret token is stored."""

    __tablename__ = "auth_sessions"
    __table_args__ = (
        Index("ix_auth_sessions_username", "username"),
        Index("ix_auth_sessions_absolute_expiry", "absolute_expires_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    # "browser" sessions use an HttpOnly cookie and CSRF tokens; "api" sessions are
    # bearer tokens for non-browser clients and are never accepted from a cookie.
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    username: Mapped[str] = mapped_column(String(120), nullable=False)
    client_ip: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    idle_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    absolute_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # A rotated session stays valid only for a short grace period so in-flight requests finish.
    rotated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_reason: Mapped[str | None] = mapped_column(String(40))


class AuthRateLimit(Base):
    """Fixed-window login attempt counter shared by every backend process."""

    __tablename__ = "auth_rate_limits"
    __table_args__ = (Index("ix_auth_rate_limits_window_end", "window_ends_at"),)

    bucket: Mapped[str] = mapped_column(String(80), primary_key=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    window_started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    window_ends_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
