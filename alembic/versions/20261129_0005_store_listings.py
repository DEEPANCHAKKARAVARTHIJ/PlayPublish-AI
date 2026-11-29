"""Persist evidence-backed profiles and versioned store listing drafts."""

import sqlalchemy as sa

from alembic import op

revision = "20261129_0005"
down_revision = "20261129_0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "game_profiles",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("application_id", sa.String(36), sa.ForeignKey("applications.id"), nullable=False),
        sa.Column("source_commit_sha", sa.String(40)),
        sa.Column("analysis_report_id", sa.String(36), sa.ForeignKey("analysis_reports.id")),
        sa.Column("facts", sa.JSON(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("application_id", name="uq_game_profile_application"),
    )
    op.create_table(
        "confirmed_application_features",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("profile_id", sa.String(36), sa.ForeignKey("game_profiles.id"), nullable=False),
        sa.Column("feature_key", sa.String(100), nullable=False),
        sa.Column("value", sa.Text()), sa.Column("status", sa.String(24), nullable=False),
        sa.Column("evidence", sa.Text()), sa.Column("confirmed_by", sa.String(120)),
        sa.Column("confirmed_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("profile_id", "feature_key", name="uq_profile_feature"),
    )
    op.create_table(
        "store_listing_drafts",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("application_id", sa.String(36), sa.ForeignKey("applications.id"), nullable=False),
        sa.Column("profile_id", sa.String(36), sa.ForeignKey("game_profiles.id"), nullable=False),
        sa.Column("source_commit_sha", sa.String(40)),
        sa.Column("analysis_report_id", sa.String(36), sa.ForeignKey("analysis_reports.id")),
        sa.Column("model", sa.String(100), nullable=False), sa.Column("prompt_version", sa.String(32), nullable=False),
        sa.Column("status", sa.String(24), nullable=False), sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_listing_draft_application", "store_listing_drafts", ["application_id", "updated_at"])
    op.create_table(
        "ai_generation_jobs",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("application_id", sa.String(36), sa.ForeignKey("applications.id"), nullable=False),
        sa.Column("profile_id", sa.String(36), sa.ForeignKey("game_profiles.id"), nullable=False),
        sa.Column("source_commit_sha", sa.String(40)),
        sa.Column("analysis_report_id", sa.String(36), sa.ForeignKey("analysis_reports.id")),
        sa.Column("model", sa.String(100), nullable=False), sa.Column("mode", sa.String(16), nullable=False),
        sa.Column("prompt_version", sa.String(32), nullable=False), sa.Column("status", sa.String(16), nullable=False),
        sa.Column("input_tokens", sa.Integer(), nullable=False), sa.Column("output_tokens", sa.Integer(), nullable=False),
        sa.Column("cost_usd", sa.Float(), nullable=False), sa.Column("error", sa.Text()),
        sa.Column("cost_is_estimate", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False), sa.Column("completed_at", sa.DateTime(timezone=True)),
    )
    op.create_table(
        "store_listing_versions",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("draft_id", sa.String(36), sa.ForeignKey("store_listing_drafts.id"), nullable=False),
        sa.Column("job_id", sa.String(36), sa.ForeignKey("ai_generation_jobs.id")),
        sa.Column("version_number", sa.Integer(), nullable=False), sa.Column("locale", sa.String(16), nullable=False),
        sa.Column("content", sa.JSON(), nullable=False), sa.Column("approved_at", sa.DateTime(timezone=True)),
        sa.Column("approved_by", sa.String(120)), sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("draft_id", "version_number", name="uq_listing_version"),
    )
    op.create_table(
        "store_listing_localizations",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("version_id", sa.String(36), sa.ForeignKey("store_listing_versions.id"), nullable=False),
        sa.Column("locale", sa.String(16), nullable=False), sa.Column("content", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.UniqueConstraint("version_id", "locale", name="uq_listing_localization"),
    )
    op.create_table(
        "ai_usage_records",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("job_id", sa.String(36), sa.ForeignKey("ai_generation_jobs.id"), unique=True, nullable=False),
        sa.Column("month", sa.String(7), nullable=False), sa.Column("model", sa.String(100), nullable=False),
        sa.Column("input_tokens", sa.Integer(), nullable=False), sa.Column("output_tokens", sa.Integer(), nullable=False),
        sa.Column("cost_usd", sa.Float(), nullable=False), sa.Column("cost_is_estimate", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("mode", sa.String(16), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_ai_usage_records_month", "ai_usage_records", ["month"])
    op.create_table(
        "ai_usage_months", sa.Column("month", sa.String(7), primary_key=True),
        sa.Column("reserved_usd", sa.Float(), nullable=False), sa.Column("spent_usd", sa.Float(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "listing_validation_findings",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("version_id", sa.String(36), sa.ForeignKey("store_listing_versions.id"), nullable=False),
        sa.Column("severity", sa.String(16), nullable=False), sa.Column("code", sa.String(64), nullable=False),
        sa.Column("message", sa.Text(), nullable=False), sa.Column("field_name", sa.String(64)),
    )
    op.create_table(
        "store_listing_approvals",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("version_id", sa.String(36), sa.ForeignKey("store_listing_versions.id"), unique=True, nullable=False),
        sa.Column("approved_by", sa.String(120), nullable=False), sa.Column("approved_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    raise RuntimeError("Listing drafts, approvals, and usage records are retained; downgrade disabled")
