"""Add analyzer versioning and isolated build job/artifact records."""

import sqlalchemy as sa

from alembic import op

revision = "20261129_0003"
down_revision = "20261129_0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("analysis_jobs") as batch:
        batch.add_column(
            sa.Column("analyzer_version", sa.String(32), nullable=False, server_default="2.0.0")
        )
        batch.add_column(
            sa.Column("force_reanalysis", sa.Boolean(), nullable=False, server_default=sa.false())
        )
        batch.add_column(sa.Column("worker_id", sa.String(36)))
        batch.add_column(sa.Column("heartbeat_at", sa.DateTime(timezone=True)))
        batch.add_column(sa.Column("lease_expires_at", sa.DateTime(timezone=True)))
        batch.add_column(sa.Column("deadline_at", sa.DateTime(timezone=True)))
        batch.add_column(
            sa.Column("cancel_requested", sa.Boolean(), nullable=False, server_default=sa.false())
        )

    with op.batch_alter_table("analysis_reports") as batch:
        batch.drop_constraint("uq_analysis_app_commit", type_="unique")
        batch.add_column(
            sa.Column("analyzer_version", sa.String(32), nullable=False, server_default="2.0.0")
        )
    op.create_index(
        "ix_analysis_report_cache",
        "analysis_reports",
        ["application_id", "commit_sha", "analyzer_version"],
    )

    op.create_table(
        "build_jobs",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("application_id", sa.String(36), sa.ForeignKey("applications.id"), nullable=False),
        sa.Column(
            "repository_connection_id",
            sa.String(36),
            sa.ForeignKey("repository_connections.id"),
            nullable=False,
        ),
        sa.Column("branch", sa.String(255), nullable=False),
        sa.Column("commit_sha", sa.String(40), nullable=False),
        sa.Column("module_path", sa.String(512), nullable=False, server_default=":"),
        sa.Column("variant", sa.String(128), nullable=False),
        sa.Column("build_type", sa.String(24), nullable=False),
        sa.Column("sign_release", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("attempt_index", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("status", sa.String(16), nullable=False, server_default="queued"),
        sa.Column("progress", sa.String(255), nullable=False, server_default="Queued"),
        sa.Column("error_category", sa.String(64)),
        sa.Column("error", sa.Text()),
        sa.Column("environment", sa.JSON()),
        sa.Column("log", sa.Text(), nullable=False, server_default=""),
        sa.Column("worker_id", sa.String(36)),
        sa.Column("heartbeat_at", sa.DateTime(timezone=True)),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True)),
        sa.Column("deadline_at", sa.DateTime(timezone=True)),
        sa.Column("cancel_requested", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "application_id",
            "commit_sha",
            "module_path",
            "variant",
            "build_type",
            "attempt_index",
            name="uq_build_attempt",
        ),
    )
    op.create_index(
        "uq_build_active_commit",
        "build_jobs",
        ["application_id", "commit_sha", "module_path", "variant", "build_type"],
        unique=True,
        sqlite_where=sa.text("status IN ('queued', 'running')"),
        postgresql_where=sa.text("status IN ('queued', 'running')"),
    )
    op.create_table(
        "build_artifacts",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("job_id", sa.String(36), sa.ForeignKey("build_jobs.id"), nullable=False),
        sa.Column("artifact_type", sa.String(16), nullable=False),
        sa.Column("relative_path", sa.String(1024), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("signed", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("validation", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_build_artifact_job", "build_artifacts", ["job_id"])


def downgrade() -> None:
    raise RuntimeError("Phase 3 build and analysis data are retained; destructive downgrade is disabled")
