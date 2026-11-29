"""Add creative asset workflow and version counters."""

import sqlalchemy as sa

from alembic import op

revision = "20261129_0007"
down_revision = "20261129_0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("store_listing_drafts", sa.Column("next_version_number", sa.Integer(), nullable=False, server_default="1"))
    op.add_column("store_listing_versions", sa.Column("provenance_verified", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("store_listing_versions", sa.Column("provider_facts_snapshot", sa.JSON(), nullable=True))
    bind = op.get_bind()
    for (draft_id,) in bind.execute(sa.text("SELECT id FROM store_listing_drafts")):
        maximum = bind.execute(sa.text("SELECT COALESCE(MAX(version_number), 0) FROM store_listing_versions WHERE draft_id=:id"), {"id": draft_id}).scalar_one()
        bind.execute(sa.text("UPDATE store_listing_drafts SET next_version_number=:next WHERE id=:id"), {"next": maximum + 1, "id": draft_id})

    op.create_table("emulator_profiles",
        sa.Column("id", sa.String(36), primary_key=True), sa.Column("name", sa.String(120), nullable=False),
        sa.Column("adb_serial", sa.String(120), nullable=False), sa.Column("disposable", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("adb_serial", name="uq_emulator_adb_serial"))
    op.create_table("screenshot_scenarios",
        sa.Column("id", sa.String(36), primary_key=True), sa.Column("application_id", sa.String(36), sa.ForeignKey("applications.id"), nullable=False),
        sa.Column("name", sa.String(120), nullable=False), sa.Column("actions", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))
    op.create_table("capture_jobs",
        sa.Column("id", sa.String(36), primary_key=True), sa.Column("application_id", sa.String(36), sa.ForeignKey("applications.id"), nullable=False),
        sa.Column("artifact_sha256", sa.String(64), nullable=False), sa.Column("source_commit_sha", sa.String(40), nullable=False),
        sa.Column("device_profile", sa.JSON(), nullable=False), sa.Column("scenario_id", sa.String(36), sa.ForeignKey("screenshot_scenarios.id"), nullable=False),
        sa.Column("status", sa.String(16), nullable=False), sa.Column("cancel_requested", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))
    op.create_table("creative_templates",
        sa.Column("id", sa.String(36), primary_key=True), sa.Column("name", sa.String(120), unique=True, nullable=False),
        sa.Column("configuration", sa.JSON(), nullable=False))
    op.create_table("asset_generation_jobs",
        sa.Column("id", sa.String(36), primary_key=True), sa.Column("application_id", sa.String(36), sa.ForeignKey("applications.id"), nullable=False),
        sa.Column("status", sa.String(16), nullable=False), sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))
    op.create_table("asset_versions",
        sa.Column("id", sa.String(36), primary_key=True), sa.Column("application_id", sa.String(36), sa.ForeignKey("applications.id"), nullable=False),
        sa.Column("job_id", sa.String(36), sa.ForeignKey("asset_generation_jobs.id")), sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("relative_path", sa.String(1024), unique=True, nullable=False), sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False), sa.Column("provenance", sa.JSON(), nullable=False),
        sa.Column("approved_sha256", sa.String(64)), sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))
    op.create_table("asset_validation_findings",
        sa.Column("id", sa.String(36), primary_key=True), sa.Column("asset_version_id", sa.String(36), sa.ForeignKey("asset_versions.id"), nullable=False),
        sa.Column("code", sa.String(64), nullable=False), sa.Column("severity", sa.String(16), nullable=False), sa.Column("details", sa.Text(), nullable=False))
    op.create_table("asset_approvals",
        sa.Column("id", sa.String(36), primary_key=True), sa.Column("asset_version_id", sa.String(36), sa.ForeignKey("asset_versions.id"), nullable=False),
        sa.Column("approved_by", sa.String(120), nullable=False), sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False), sa.UniqueConstraint("asset_version_id", name="uq_asset_approval_version"))


def downgrade() -> None:
    raise RuntimeError("Creative asset records are retained; downgrade disabled")
