"""Add persistent Play Console browser and reconciliation workflows."""

import sqlalchemy as sa

from alembic import op

revision = "20261205_0011"
down_revision = "20261130_0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "play_console_package_leases",
        sa.Column("package_name", sa.String(255), primary_key=True),
        sa.Column("owner_kind", sa.String(24), nullable=False),
        sa.Column("owner_id", sa.String(36), nullable=False),
        sa.Column("state", sa.String(24), nullable=False, server_default="held"),
        sa.Column("account_identity_hash", sa.String(64)),
        sa.Column("acquired_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "console_browser_profiles",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "application_id", sa.String(36), sa.ForeignKey("applications.id"), nullable=False
        ),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("profile_key", sa.String(36), nullable=False, unique=True),
        sa.Column("selected_account_label", sa.String(100), nullable=False),
        sa.Column("account_identity_hash", sa.String(64)),
        sa.Column("created_by", sa.String(120), nullable=False),
        sa.Column("state", sa.String(24), nullable=False, server_default="ready"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("application_id", "name", name="uq_console_profile_app_name"),
    )
    op.create_table(
        "console_browser_sessions",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "application_id", sa.String(36), sa.ForeignKey("applications.id"), nullable=False
        ),
        sa.Column(
            "profile_id",
            sa.String(36),
            sa.ForeignKey("console_browser_profiles.id"),
            nullable=False,
        ),
        sa.Column("package_name", sa.String(255), nullable=False),
        sa.Column("execution_mode", sa.String(16), nullable=False),
        sa.Column("account_identity_hash", sa.String(64)),
        sa.Column("state", sa.String(32), nullable=False, server_default="queued"),
        sa.Column("browser_version", sa.String(80)),
        sa.Column("current_origin", sa.String(255)),
        sa.Column("worker_id", sa.String(36)),
        sa.Column("lease_generation", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("deadline_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_health_check_at", sa.DateTime(timezone=True)),
        sa.Column("last_error_code", sa.String(64)),
        sa.Column("cancel_requested", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_by", sa.String(120), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("closed_at", sa.DateTime(timezone=True)),
    )
    op.create_table(
        "console_browser_jobs",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "application_id", sa.String(36), sa.ForeignKey("applications.id"), nullable=False
        ),
        sa.Column(
            "session_id",
            sa.String(36),
            sa.ForeignKey("console_browser_sessions.id"),
            nullable=False,
        ),
        sa.Column(
            "profile_id",
            sa.String(36),
            sa.ForeignKey("console_browser_profiles.id"),
            nullable=False,
        ),
        sa.Column("manifest_id", sa.String(36), sa.ForeignKey("release_manifests.id")),
        sa.Column("compliance_report_id", sa.String(36), sa.ForeignKey("compliance_reports.id")),
        sa.Column("package_name", sa.String(255), nullable=False),
        sa.Column("workflow_type", sa.String(40), nullable=False),
        sa.Column("execution_mode", sa.String(16), nullable=False),
        sa.Column("account_identity_hash", sa.String(64)),
        sa.Column("action_plan", sa.JSON(), nullable=False),
        sa.Column("workflow_metadata", sa.JSON(), nullable=False),
        sa.Column("plan_fingerprint", sa.String(64), nullable=False),
        sa.Column("next_action_index", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("state", sa.String(32), nullable=False, server_default="prepared"),
        sa.Column("progress", sa.String(500), nullable=False, server_default="Prepared locally"),
        sa.Column("error_code", sa.String(64)),
        sa.Column("worker_id", sa.String(36)),
        sa.Column("lease_generation", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True)),
        sa.Column("deadline_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("cancel_requested", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("approved_by", sa.String(120)),
        sa.Column("approved_at", sa.DateTime(timezone=True)),
        sa.Column("approval_expires_at", sa.DateTime(timezone=True)),
        sa.Column("created_by", sa.String(120), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "console_browser_action_attempts",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "job_id", sa.String(36), sa.ForeignKey("console_browser_jobs.id"), nullable=False
        ),
        sa.Column("action_index", sa.Integer(), nullable=False),
        sa.Column("action_type", sa.String(40), nullable=False),
        sa.Column("state", sa.String(24), nullable=False),
        sa.Column("summary", sa.String(500), nullable=False),
        sa.Column("evidence_id", sa.String(36)),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
    )
    op.create_table(
        "console_browser_page_evidence",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "application_id", sa.String(36), sa.ForeignKey("applications.id"), nullable=False
        ),
        sa.Column(
            "session_id",
            sa.String(36),
            sa.ForeignKey("console_browser_sessions.id"),
            nullable=False,
        ),
        sa.Column("job_id", sa.String(36), sa.ForeignKey("console_browser_jobs.id")),
        sa.Column("origin", sa.String(255), nullable=False),
        sa.Column("path", sa.String(500), nullable=False),
        sa.Column("title_redacted", sa.String(300), nullable=False),
        sa.Column("snapshot_redacted", sa.JSON(), nullable=False),
        sa.Column("screenshot_path", sa.String(500)),
        sa.Column("screenshot_sha256", sa.String(64)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "console_manual_interventions",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "application_id", sa.String(36), sa.ForeignKey("applications.id"), nullable=False
        ),
        sa.Column(
            "session_id",
            sa.String(36),
            sa.ForeignKey("console_browser_sessions.id"),
            nullable=False,
        ),
        sa.Column("job_id", sa.String(36), sa.ForeignKey("console_browser_jobs.id")),
        sa.Column("intervention_type", sa.String(32), nullable=False),
        sa.Column("message", sa.String(500), nullable=False),
        sa.Column("state", sa.String(24), nullable=False, server_default="pending"),
        sa.Column("requested_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("resolved_at", sa.DateTime(timezone=True)),
        sa.Column("resolved_by", sa.String(120)),
        sa.Column("decision", sa.String(32)),
    )
    op.create_table(
        "console_browser_approvals",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "job_id", sa.String(36), sa.ForeignKey("console_browser_jobs.id"), nullable=False
        ),
        sa.Column("manifest_id", sa.String(36), sa.ForeignKey("release_manifests.id")),
        sa.Column("compliance_report_id", sa.String(36), sa.ForeignKey("compliance_reports.id")),
        sa.Column("plan_fingerprint", sa.String(64), nullable=False),
        sa.Column("package_name", sa.String(255), nullable=False),
        sa.Column("execution_mode", sa.String(16), nullable=False),
        sa.Column("account_identity_hash", sa.String(64)),
        sa.Column("approved_by", sa.String(120), nullable=False),
        sa.Column("developer_authorized", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("job_id", "plan_fingerprint", name="uq_browser_approval_plan"),
    )
    op.create_table(
        "play_reconciliation_records",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "application_id", sa.String(36), sa.ForeignKey("applications.id"), nullable=False
        ),
        sa.Column(
            "manifest_id", sa.String(36), sa.ForeignKey("release_manifests.id"), nullable=False
        ),
        sa.Column("source_job_id", sa.String(36), sa.ForeignKey("publishing_jobs.id")),
        sa.Column("browser_job_id", sa.String(36), sa.ForeignKey("console_browser_jobs.id")),
        sa.Column("package_name", sa.String(255), nullable=False),
        sa.Column("manifest_fingerprint", sa.String(64), nullable=False),
        sa.Column("observed_track", sa.String(80)),
        sa.Column("observed_version_code", sa.Integer()),
        sa.Column("observed_status", sa.String(32), nullable=False),
        sa.Column("evidence_note", sa.String(2000), nullable=False),
        sa.Column("evidence_ids", sa.JSON(), nullable=False),
        sa.Column("developer_confirmed", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("lock_released", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("confirmed_by", sa.String(120), nullable=False),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "play_testing_status",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "application_id", sa.String(36), sa.ForeignKey("applications.id"), nullable=False
        ),
        sa.Column("account_type", sa.String(24), nullable=False, server_default="unknown"),
        sa.Column("account_created_at", sa.DateTime(timezone=True)),
        sa.Column("account_requirement", sa.String(32), nullable=False, server_default="unknown"),
        sa.Column("internal_test_status", sa.String(24), nullable=False, server_default="unknown"),
        sa.Column("closed_test_status", sa.String(24), nullable=False, server_default="unknown"),
        sa.Column("verified_tester_count", sa.Integer()),
        sa.Column("continuous_opt_in_days", sa.Integer()),
        sa.Column(
            "production_access_status", sa.String(24), nullable=False, server_default="unknown"
        ),
        sa.Column("evidence_note", sa.String(2000)),
        sa.Column("official_source_url", sa.String(500), nullable=False),
        sa.Column("source_checked_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("verified_by", sa.String(120)),
        sa.Column("verified_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("application_id", name="uq_play_testing_status_app"),
    )


def downgrade() -> None:
    raise RuntimeError(
        "Browser profiles, evidence and Play reconciliation history are retained; downgrade disabled"
    )
