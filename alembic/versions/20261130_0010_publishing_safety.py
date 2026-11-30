"""Bind publishing approvals and locks to credential and state evidence."""

import sqlalchemy as sa

from alembic import op

revision = "20261130_0010"
down_revision = "20261130_0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("google_play_connections") as batch:
        batch.add_column(sa.Column("credential_identity_hash", sa.String(64), nullable=True))
        batch.add_column(sa.Column("approved_credential_identity_hash", sa.String(64), nullable=True))
        batch.add_column(sa.Column("connection_approval_expires_at", sa.DateTime(timezone=True), nullable=True))
    with op.batch_alter_table("release_manifests") as batch:
        batch.add_column(sa.Column("execution_mode", sa.String(16), nullable=False, server_default="mock"))
        batch.add_column(sa.Column("credential_identity_hash", sa.String(64), nullable=True))
        batch.add_column(sa.Column("required_operations", sa.JSON(), nullable=False, server_default=sa.text("'[]'")))
        batch.add_column(sa.Column("excluded_operations", sa.JSON(), nullable=False, server_default=sa.text("'{}'")))
    with op.batch_alter_table("publishing_jobs") as batch:
        batch.add_column(sa.Column("lease_generation", sa.Integer(), nullable=False, server_default="0"))
    with op.batch_alter_table("play_edit_sessions") as batch:
        batch.add_column(sa.Column("mode", sa.String(16), nullable=False, server_default="mock"))
        batch.add_column(sa.Column("credential_identity_hash", sa.String(64), nullable=True))
        batch.add_column(sa.Column("active_operation_job_id", sa.String(36), nullable=True))
        batch.add_column(sa.Column("content_fingerprint", sa.String(64), nullable=True))
        batch.add_column(sa.Column("validated_fingerprint", sa.String(64), nullable=True))
    with op.batch_alter_table("publishing_approvals") as batch:
        batch.add_column(sa.Column("execution_mode", sa.String(16), nullable=False, server_default="mock"))
        batch.add_column(sa.Column("credential_identity_hash", sa.String(64), nullable=True))
        batch.add_column(sa.Column("operation_payload_fingerprint", sa.String(64), nullable=False, server_default=""))
        batch.add_column(sa.Column("destination_track", sa.String(80), nullable=False, server_default=""))
        batch.add_column(sa.Column("edit_session_id", sa.String(36), nullable=True))
        batch.add_column(sa.Column("preview_fingerprint", sa.String(64), nullable=False, server_default=""))
        batch.add_column(sa.Column("developer_authorized", sa.Boolean(), nullable=False, server_default=sa.false()))
        batch.add_column(sa.Column("external_change_preview", sa.JSON(), nullable=False, server_default=sa.text("'{}'")))
        batch.add_column(sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True))
    with op.batch_alter_table("image_upload_records") as batch:
        batch.add_column(sa.Column("before_snapshot", sa.JSON(), nullable=False, server_default=sa.text("'{}'")))
        batch.add_column(sa.Column("after_snapshot", sa.JSON(), nullable=False, server_default=sa.text("'{}'")))
        batch.add_column(sa.Column("external_response", sa.JSON(), nullable=False, server_default=sa.text("'{}'")))
    op.create_table(
        "google_play_package_locks",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("package_name", sa.String(255), nullable=False),
        sa.Column("credential_identity_hash", sa.String(64), nullable=False),
        sa.Column("publishing_job_id", sa.String(36), sa.ForeignKey("publishing_jobs.id"), nullable=True),
        sa.Column("state", sa.String(24), nullable=False, server_default="held"),
        sa.Column("lease_generation", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("package_name", "credential_identity_hash", name="uq_google_play_package_credential_lock"),
    )


def downgrade() -> None:
    raise RuntimeError("Publishing approvals, locks, and safety evidence are retained; downgrade disabled")
