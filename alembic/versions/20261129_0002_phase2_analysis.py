"""Persist GitHub connections and evidence-backed analysis."""

import hashlib
import json

import sqlalchemy as sa

from alembic import op

revision = "20261129_0002"
down_revision = "20261129_0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "workflow_runs",
        sa.Column("request_fingerprint", sa.String(64), nullable=False, server_default=""),
    )
    bind = op.get_bind()
    for row in bind.execute(sa.text("SELECT id, mode FROM workflow_runs")):
        fingerprint = hashlib.sha256(
            json.dumps({"mode": row.mode}, sort_keys=True).encode()
        ).hexdigest()
        bind.execute(
            sa.text("UPDATE workflow_runs SET request_fingerprint=:fingerprint WHERE id=:id"),
            {"fingerprint": fingerprint, "id": row.id},
        )
    op.create_table(
        "repository_connections",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "application_id", sa.String(36), sa.ForeignKey("applications.id"), nullable=False
        ),
        sa.Column("owner", sa.String(100), nullable=False),
        sa.Column("repository", sa.String(100), nullable=False),
        sa.Column("visibility", sa.String(16), nullable=False),
        sa.Column("default_branch", sa.String(255), nullable=False),
        sa.Column("repository_size_kb", sa.Integer(), nullable=False),
        sa.Column("connected_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("application_id", name="uq_repository_application"),
    )
    op.create_table(
        "analysis_jobs",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "application_id", sa.String(36), sa.ForeignKey("applications.id"), nullable=False
        ),
        sa.Column(
            "repository_connection_id",
            sa.String(36),
            sa.ForeignKey("repository_connections.id"),
            nullable=False,
        ),
        sa.Column("branch", sa.String(255), nullable=False),
        sa.Column("commit_sha", sa.String(40), nullable=False),
        sa.Column("attempt_index", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("progress", sa.String(255), nullable=False),
        sa.Column("attempt_count", sa.Integer(), nullable=False),
        sa.Column("error", sa.Text()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "application_id", "commit_sha", "attempt_index", name="uq_analysis_attempt"
        ),
    )
    op.create_index(
        "uq_analysis_active_commit",
        "analysis_jobs",
        ["application_id", "commit_sha"],
        unique=True,
        sqlite_where=sa.text("status IN ('queued', 'running')"),
        postgresql_where=sa.text("status IN ('queued', 'running')"),
    )
    op.create_table(
        "analysis_reports",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "job_id", sa.String(36), sa.ForeignKey("analysis_jobs.id"), unique=True, nullable=False
        ),
        sa.Column(
            "application_id", sa.String(36), sa.ForeignKey("applications.id"), nullable=False
        ),
        sa.Column("commit_sha", sa.String(40), nullable=False),
        sa.Column("summary", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("application_id", "commit_sha", name="uq_analysis_app_commit"),
    )
    op.create_table(
        "evidence_records",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("report_id", sa.String(36), sa.ForeignKey("analysis_reports.id"), nullable=False),
        sa.Column("category", sa.String(64), nullable=False),
        sa.Column("detected_value", sa.Text(), nullable=False),
        sa.Column("source_file", sa.String(1024), nullable=False),
        sa.Column("source_line", sa.Integer()),
        sa.Column("evidence", sa.Text(), nullable=False),
        sa.Column("confidence", sa.String(16), nullable=False),
        sa.Column("verification_status", sa.String(16), nullable=False),
        sa.Column("recommended_action", sa.Text(), nullable=False),
    )
    op.create_table(
        "detected_dependencies",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("report_id", sa.String(36), sa.ForeignKey("analysis_reports.id"), nullable=False),
        sa.Column("coordinate", sa.String(500), nullable=False),
        sa.Column("source_file", sa.String(1024), nullable=False),
        sa.Column("source_line", sa.Integer()),
        sa.Column("evidence", sa.Text(), nullable=False),
        sa.Column("category", sa.String(64), nullable=False),
        sa.Column("confidence", sa.String(16), nullable=False),
        sa.Column("verification_status", sa.String(16), nullable=False),
    )
    op.create_table(
        "detected_permissions",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("report_id", sa.String(36), sa.ForeignKey("analysis_reports.id"), nullable=False),
        sa.Column("permission", sa.String(255), nullable=False),
        sa.Column("source_file", sa.String(1024), nullable=False),
        sa.Column("source_line", sa.Integer()),
        sa.Column("confidence", sa.String(16), nullable=False),
        sa.Column("verification_status", sa.String(16), nullable=False),
    )
    op.create_table(
        "compliance_findings",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("report_id", sa.String(36), sa.ForeignKey("analysis_reports.id"), nullable=False),
        sa.Column("category", sa.String(64), nullable=False),
        sa.Column("detected_value", sa.Text(), nullable=False),
        sa.Column("source_file", sa.String(1024), nullable=False),
        sa.Column("source_line", sa.Integer()),
        sa.Column("evidence", sa.Text(), nullable=False),
        sa.Column("confidence", sa.String(16), nullable=False),
        sa.Column("verification_status", sa.String(16), nullable=False),
        sa.Column("recommended_action", sa.Text(), nullable=False),
    )


def downgrade() -> None:
    raise RuntimeError("Phase 2 analysis data is retained; destructive downgrade is disabled")
