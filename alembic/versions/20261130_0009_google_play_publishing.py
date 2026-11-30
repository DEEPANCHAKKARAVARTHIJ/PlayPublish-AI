"""Persist Google Play connections, release manifests, and operation history."""

import sqlalchemy as sa

from alembic import op

revision = "20261130_0009"
down_revision = "20261129_0008"
branch_labels = None
depends_on = None


def _table(name: str, *columns: sa.Column, constraints=()) -> None:
    op.create_table(name, *columns, *constraints)


def upgrade() -> None:
    with op.batch_alter_table("policy_sources") as batch_op:
        batch_op.alter_column("retrieved_date", existing_type=sa.String(10), nullable=True)
    op.add_column("policy_sources", sa.Column("reference_status", sa.String(32), nullable=False, server_default="referenced_only"))
    op.add_column("policy_sources", sa.Column("referenced_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("capture_jobs", sa.Column("device_serial", sa.String(255), nullable=False, server_default=""))
    op.add_column("capture_jobs", sa.Column("worker_id", sa.String(36), nullable=True))
    op.add_column("capture_jobs", sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("capture_jobs", sa.Column("deadline_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("capture_jobs", sa.Column("error_code", sa.String(64), nullable=True))
    _table("capture_device_leases", sa.Column("id", sa.String(36), primary_key=True),
           sa.Column("device_serial", sa.String(255), nullable=False),
           sa.Column("capture_job_id", sa.String(36), sa.ForeignKey("capture_jobs.id"), nullable=False),
           sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=False),
           constraints=[sa.UniqueConstraint("device_serial", name="uq_capture_device_lease_serial"),
                        sa.UniqueConstraint("capture_job_id", name="uq_capture_device_lease_job")])
    uid = lambda: sa.Column("id", sa.String(36), primary_key=True)
    created = lambda: sa.Column("created_at", sa.DateTime(timezone=True), nullable=False)
    app = lambda: sa.Column("application_id", sa.String(36), sa.ForeignKey("applications.id"), nullable=False)
    _table("google_play_connections", uid(), app(), sa.Column("mode", sa.String(16), nullable=False),
           sa.Column("package_name", sa.String(255), nullable=False), sa.Column("credential_reference", sa.String(255)),
           sa.Column("status", sa.String(32), nullable=False), sa.Column("last_checked_at", sa.DateTime(timezone=True)),
           sa.Column("connection_approved_at", sa.DateTime(timezone=True)), sa.Column("connection_approved_by", sa.String(120)),
           sa.Column("last_error_code", sa.String(64)), sa.Column("credential_expires_at", sa.DateTime(timezone=True)),
           created(), sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
           constraints=[sa.UniqueConstraint("application_id", name="uq_google_play_connection_app")])
    op.add_column("google_play_connections", sa.Column("active_edit_job_id", sa.String(36), nullable=True))
    _table("release_manifests", uid(), app(), sa.Column("artifact_id", sa.String(36), sa.ForeignKey("build_artifacts.id"), nullable=False),
           sa.Column("analysis_report_id", sa.String(36), sa.ForeignKey("analysis_reports.id"), nullable=False),
           sa.Column("listing_version_id", sa.String(36), sa.ForeignKey("store_listing_versions.id"), nullable=False),
           sa.Column("compliance_report_id", sa.String(36), sa.ForeignKey("compliance_reports.id"), nullable=False),
           sa.Column("commit_sha", sa.String(40), nullable=False), sa.Column("package_name", sa.String(255), nullable=False),
           sa.Column("version_code", sa.Integer(), nullable=False), sa.Column("version_name", sa.String(120), nullable=False),
           sa.Column("artifact_sha256", sa.String(64), nullable=False), sa.Column("certificate_sha256", sa.String(64), nullable=False),
           sa.Column("creative_asset_ids", sa.JSON(), nullable=False), sa.Column("track", sa.String(80), nullable=False),
           sa.Column("release_notes", sa.JSON(), nullable=False), sa.Column("intended_status", sa.String(32), nullable=False),
           sa.Column("manifest", sa.JSON(), nullable=False), sa.Column("fingerprint", sa.String(64), nullable=False),
           sa.Column("approved_at", sa.DateTime(timezone=True)), sa.Column("approved_by", sa.String(120)), created(),
           constraints=[sa.UniqueConstraint("application_id", "fingerprint", name="uq_release_manifest_fingerprint")])
    _table("publishing_jobs", uid(), app(), sa.Column("manifest_id", sa.String(36), sa.ForeignKey("release_manifests.id"), nullable=False),
           sa.Column("mode", sa.String(16), nullable=False), sa.Column("idempotency_key", sa.String(128), nullable=False),
           sa.Column("operation", sa.String(64), nullable=False),
           sa.Column("operation_payload", sa.JSON(), nullable=False), sa.Column("state", sa.String(32), nullable=False),
           sa.Column("progress", sa.String(255), nullable=False), sa.Column("worker_id", sa.String(36)),
           sa.Column("heartbeat_at", sa.DateTime(timezone=True)), sa.Column("lease_expires_at", sa.DateTime(timezone=True)), sa.Column("deadline_at", sa.DateTime(timezone=True)),
           sa.Column("cancel_requested", sa.Boolean(), nullable=False), sa.Column("error_code", sa.String(64)),
           created(), sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
           constraints=[sa.UniqueConstraint("application_id", "idempotency_key", name="uq_publishing_job_app_idempotency")])
    _table("play_edit_sessions", uid(), app(), sa.Column("job_id", sa.String(36), sa.ForeignKey("publishing_jobs.id"), nullable=False),
           sa.Column("package_name", sa.String(255), nullable=False), sa.Column("edit_id", sa.String(255), nullable=False),
           sa.Column("state", sa.String(32), nullable=False), sa.Column("expires_at", sa.DateTime(timezone=True)),
           sa.Column("last_reconciled_at", sa.DateTime(timezone=True)), created(),
           constraints=[sa.UniqueConstraint("application_id", "edit_id", name="uq_play_edit_app_external_id")])
    _table("bundle_upload_records", uid(), sa.Column("edit_session_id", sa.String(36), sa.ForeignKey("play_edit_sessions.id"), nullable=False),
           sa.Column("artifact_sha256", sa.String(64), nullable=False), sa.Column("version_code", sa.Integer(), nullable=False),
           sa.Column("state", sa.String(32), nullable=False), sa.Column("external_sha256", sa.String(64)),
           sa.Column("external_sha1", sa.String(40)), sa.Column("error_code", sa.String(64)), created(),
           constraints=[sa.UniqueConstraint("edit_session_id", "artifact_sha256", name="uq_bundle_upload_edit_sha")])
    _table("listing_sync_records", uid(), sa.Column("edit_session_id", sa.String(36), sa.ForeignKey("play_edit_sessions.id"), nullable=False),
           sa.Column("listing_version_id", sa.String(36), sa.ForeignKey("store_listing_versions.id"), nullable=False),
           sa.Column("locale", sa.String(16), nullable=False), sa.Column("before_snapshot", sa.JSON(), nullable=False),
           sa.Column("after_snapshot", sa.JSON(), nullable=False), sa.Column("state", sa.String(32), nullable=False), created())
    _table("image_upload_records", uid(), sa.Column("edit_session_id", sa.String(36), sa.ForeignKey("play_edit_sessions.id"), nullable=False),
           sa.Column("asset_version_id", sa.String(36), sa.ForeignKey("asset_versions.id"), nullable=False),
           sa.Column("locale", sa.String(16), nullable=False), sa.Column("image_type", sa.String(32), nullable=False),
           sa.Column("ordering_index", sa.Integer(), nullable=False), sa.Column("state", sa.String(32), nullable=False), created())
    _table("track_snapshots", uid(), app(), sa.Column("edit_session_id", sa.String(36), sa.ForeignKey("play_edit_sessions.id"), nullable=False),
           sa.Column("track_id", sa.String(120), nullable=False), sa.Column("payload", sa.JSON(), nullable=False),
           sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False))
    _table("publishing_approvals", uid(), app(), sa.Column("manifest_id", sa.String(36), sa.ForeignKey("release_manifests.id"), nullable=False),
           sa.Column("action", sa.String(64), nullable=False), sa.Column("fingerprint", sa.String(64), nullable=False),
           sa.Column("approved_by", sa.String(120), nullable=False), sa.Column("approved_at", sa.DateTime(timezone=True), nullable=False),
           constraints=[sa.UniqueConstraint("manifest_id", "action", "fingerprint", name="uq_publishing_approval_action_fingerprint")])
    _table("external_operation_attempts", uid(), app(), sa.Column("job_id", sa.String(36), sa.ForeignKey("publishing_jobs.id"), nullable=False),
           sa.Column("operation", sa.String(64), nullable=False), sa.Column("idempotency_key", sa.String(128), nullable=False),
           sa.Column("request_fingerprint", sa.String(64), nullable=False), sa.Column("state", sa.String(32), nullable=False),
           sa.Column("response_summary", sa.JSON(), nullable=False), sa.Column("error_code", sa.String(64)), created(),
           constraints=[sa.UniqueConstraint("application_id", "idempotency_key", name="uq_external_operation_app_idempotency")])
    _table("sanitized_audit_logs", uid(), app(), sa.Column("actor", sa.String(120), nullable=False),
           sa.Column("action", sa.String(64), nullable=False), sa.Column("state", sa.String(32), nullable=False),
           sa.Column("fingerprint", sa.String(64)), sa.Column("details", sa.JSON(), nullable=False), created())


def downgrade() -> None:
    raise RuntimeError("Publishing records and audit history are retained; downgrade disabled")
