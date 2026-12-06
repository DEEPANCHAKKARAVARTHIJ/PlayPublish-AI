"""Indexes for keyset-paginated activity history and batched dashboard summaries."""

from alembic import op

revision = "20261206_0015"
down_revision = "20261206_0014"
branch_labels = None
depends_on = None

INDEXES = (
    ("ix_p11_orchestration_events_created", "orchestration_events", ["created_at", "id"]),
    ("ix_p11_agent_executions_started", "orchestration_agent_executions", ["started_at", "id"]),
    ("ix_p11_orchestration_runs_app_created", "orchestration_runs", ["application_id", "created_at"]),
    ("ix_p11_analysis_jobs_app_created", "analysis_jobs", ["application_id", "created_at"]),
    ("ix_p11_analysis_jobs_created", "analysis_jobs", ["created_at", "id"]),
    ("ix_p11_build_jobs_app_created", "build_jobs", ["application_id", "created_at"]),
    ("ix_p11_build_jobs_created", "build_jobs", ["created_at", "id"]),
    ("ix_p11_ai_jobs_app_created", "ai_generation_jobs", ["application_id", "created_at"]),
    ("ix_p11_audit_app_created", "sanitized_audit_logs", ["application_id", "created_at"]),
    ("ix_p11_audit_created", "sanitized_audit_logs", ["created_at", "id"]),
    ("ix_p11_asset_versions_app_created", "asset_versions", ["application_id", "created_at"]),
    ("ix_p11_asset_approvals_created", "asset_approvals", ["created_at", "id"]),
    ("ix_p11_listing_approvals_approved", "store_listing_approvals", ["approved_at", "id"]),
    ("ix_p11_listing_versions_app_created", "store_listing_versions", ["application_id", "created_at"]),
    ("ix_p11_compliance_approvals_approved", "compliance_approvals", ["approved_at", "id"]),
    ("ix_p11_browser_attempts_started", "console_browser_action_attempts", ["started_at", "id"]),
    ("ix_p11_reconciliation_confirmed", "play_reconciliation_records", ["confirmed_at", "id"]),
    ("ix_p11_manifests_app_created", "release_manifests", ["application_id", "created_at"]),
    ("ix_p11_analysis_reports_app_created", "analysis_reports", ["application_id", "created_at"]),
)


def upgrade() -> None:
    for name, table, columns in INDEXES:
        op.create_index(name, table, columns)


def downgrade() -> None:
    for name, table, _columns in reversed(INDEXES):
        op.drop_index(name, table_name=table)
