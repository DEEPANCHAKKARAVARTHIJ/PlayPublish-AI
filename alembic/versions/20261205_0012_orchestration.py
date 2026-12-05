"""Add Phase 9 orchestration state and Phase 8 browser safety bindings."""

import sqlalchemy as sa

from alembic import op

revision = "20261205_0012"
down_revision = "20261205_0011"
branch_labels = None
depends_on = None

ACTIVE_RUN_SQL = (
    "state IN ('draft','queued','running','waiting_dependencies',"
    "'waiting_developer_input','waiting_approval','blocked','unknown_external_outcome')"
)


def _ts(name: str, nullable: bool = True) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


def upgrade() -> None:
    # --- Phase 8 safety bindings (additive) ---------------------------------------
    with op.batch_alter_table("console_browser_profiles") as batch:
        batch.add_column(sa.Column("account_identity_source", sa.String(32)))
    with op.batch_alter_table("console_browser_sessions") as batch:
        batch.add_column(sa.Column("account_identity_source", sa.String(32)))
        batch.add_column(_ts("account_verified_at"))
        batch.add_column(sa.Column("observed_account_hash", sa.String(64)))
        batch.add_column(_ts("observed_account_at"))
    with op.batch_alter_table("console_browser_jobs") as batch:
        batch.add_column(sa.Column("console_identity", sa.JSON()))
        batch.add_column(
            sa.Column("authorization_sequence", sa.Integer(), nullable=False, server_default="0")
        )
    with op.batch_alter_table("console_browser_approvals") as batch:
        batch.add_column(
            sa.Column("authorized_sequence", sa.Integer(), nullable=False, server_default="0")
        )
        batch.add_column(_ts("approved_at"))
    with op.batch_alter_table("play_reconciliation_records") as batch:
        batch.alter_column("manifest_id", existing_type=sa.String(36), nullable=True)
        batch.alter_column("manifest_fingerprint", existing_type=sa.String(64), nullable=True)
        batch.add_column(sa.Column("plan_fingerprint", sa.String(64)))
    # Existing developer-typed confirmations were never independently observed.
    op.execute(
        "UPDATE console_browser_profiles SET account_identity_source = 'developer_confirmed' "
        "WHERE account_identity_hash IS NOT NULL"
    )
    op.execute(
        "UPDATE console_browser_sessions SET account_identity_source = 'developer_confirmed' "
        "WHERE account_identity_hash IS NOT NULL"
    )

    # --- Phase 9 orchestration ------------------------------------------------------
    op.create_table(
        "orchestration_definitions",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("template_key", sa.String(80), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(160), nullable=False),
        sa.Column("description", sa.String(1000), nullable=False),
        sa.Column("graph", sa.JSON(), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        _ts("created_at", False),
        sa.UniqueConstraint("template_key", "version", name="uq_orchestration_definition_version"),
    )
    op.create_table(
        "orchestration_runs",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "application_id", sa.String(36), sa.ForeignKey("applications.id"), nullable=False
        ),
        sa.Column(
            "definition_id",
            sa.String(36),
            sa.ForeignKey("orchestration_definitions.id"),
            nullable=False,
        ),
        sa.Column("template_key", sa.String(80), nullable=False),
        sa.Column("execution_mode", sa.String(24), nullable=False),
        sa.Column("simulated", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("state", sa.String(32), nullable=False, server_default="queued"),
        sa.Column("idempotency_key", sa.String(160), nullable=False),
        sa.Column("input_snapshot", sa.JSON(), nullable=False),
        sa.Column("input_fingerprint", sa.String(64), nullable=False),
        sa.Column("commit_sha", sa.String(40)),
        sa.Column("readiness", sa.JSON()),
        sa.Column("progress", sa.String(500), nullable=False, server_default="Queued"),
        sa.Column("error_code", sa.String(64)),
        sa.Column("cancel_requested", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("requested_by", sa.String(120), nullable=False),
        _ts("deadline_at", False),
        _ts("started_at"),
        _ts("completed_at"),
        _ts("created_at", False),
        _ts("updated_at", False),
        sa.UniqueConstraint(
            "application_id", "idempotency_key", name="uq_orchestration_run_idempotency"
        ),
    )
    op.create_index(
        "uq_orchestration_active_template",
        "orchestration_runs",
        ["application_id", "template_key"],
        unique=True,
        sqlite_where=sa.text(ACTIVE_RUN_SQL),
        postgresql_where=sa.text(ACTIVE_RUN_SQL),
    )
    op.create_table(
        "orchestration_steps",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "run_id", sa.String(36), sa.ForeignKey("orchestration_runs.id"), nullable=False
        ),
        sa.Column("step_key", sa.String(80), nullable=False),
        sa.Column("agent_key", sa.String(80), nullable=False),
        sa.Column("name", sa.String(160), nullable=False),
        sa.Column("order_index", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("optional", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("state", sa.String(32), nullable=False, server_default="waiting_dependencies"),
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("max_attempts", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("worker_id", sa.String(36)),
        sa.Column("lease_generation", sa.Integer(), nullable=False, server_default="0"),
        _ts("lease_expires_at"),
        _ts("heartbeat_at"),
        _ts("next_attempt_at"),
        _ts("deadline_at"),
        sa.Column("timeout_seconds", sa.Integer(), nullable=False, server_default="600"),
        sa.Column("input_fingerprint", sa.String(64)),
        sa.Column("output_summary", sa.JSON()),
        sa.Column("output_fingerprint", sa.String(64)),
        sa.Column("waiting_reason", sa.String(500)),
        sa.Column("missing_inputs", sa.JSON()),
        sa.Column("error_code", sa.String(64)),
        sa.Column("error_message", sa.String(500)),
        sa.Column("external_kind", sa.String(40)),
        sa.Column("external_id", sa.String(64)),
        _ts("invalidated_at"),
        sa.Column("invalidation_reason", sa.String(300)),
        _ts("started_at"),
        _ts("completed_at"),
        _ts("updated_at", False),
        sa.UniqueConstraint("run_id", "step_key", name="uq_orchestration_step_key"),
    )
    op.create_index("ix_orchestration_steps_state", "orchestration_steps", ["state"])
    op.create_table(
        "orchestration_step_dependencies",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "run_id", sa.String(36), sa.ForeignKey("orchestration_runs.id"), nullable=False
        ),
        sa.Column(
            "step_id", sa.String(36), sa.ForeignKey("orchestration_steps.id"), nullable=False
        ),
        sa.Column(
            "depends_on_step_id",
            sa.String(36),
            sa.ForeignKey("orchestration_steps.id"),
            nullable=False,
        ),
        sa.UniqueConstraint("step_id", "depends_on_step_id", name="uq_orchestration_dependency"),
    )
    op.create_table(
        "orchestration_agent_executions",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "run_id", sa.String(36), sa.ForeignKey("orchestration_runs.id"), nullable=False
        ),
        sa.Column(
            "step_id", sa.String(36), sa.ForeignKey("orchestration_steps.id"), nullable=False
        ),
        sa.Column("agent_key", sa.String(80), nullable=False),
        sa.Column("attempt_number", sa.Integer(), nullable=False),
        sa.Column("worker_id", sa.String(36), nullable=False),
        sa.Column("lease_generation", sa.Integer(), nullable=False),
        sa.Column("outcome", sa.String(32), nullable=False, server_default="running"),
        sa.Column("error_code", sa.String(64)),
        sa.Column("error_message", sa.String(500)),
        _ts("retry_at"),
        sa.Column("simulated", sa.Boolean(), nullable=False, server_default=sa.false()),
        _ts("started_at", False),
        _ts("finished_at"),
        sa.Column("duration_ms", sa.Integer()),
        sa.UniqueConstraint("step_id", "attempt_number", name="uq_orchestration_attempt"),
    )
    op.create_table(
        "orchestration_artifact_refs",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "run_id", sa.String(36), sa.ForeignKey("orchestration_runs.id"), nullable=False
        ),
        sa.Column(
            "step_id", sa.String(36), sa.ForeignKey("orchestration_steps.id"), nullable=False
        ),
        sa.Column(
            "application_id", sa.String(36), sa.ForeignKey("applications.id"), nullable=False
        ),
        sa.Column("direction", sa.String(8), nullable=False),
        sa.Column("ref_kind", sa.String(40), nullable=False),
        sa.Column("ref_id", sa.String(64), nullable=False),
        sa.Column("sha256", sa.String(64)),
        sa.Column("commit_sha", sa.String(40)),
        sa.Column("simulated", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("valid", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("invalidation_reason", sa.String(300)),
        sa.Column("details", sa.JSON(), nullable=False),
        _ts("created_at", False),
    )
    op.create_index("ix_orchestration_refs_run", "orchestration_artifact_refs", ["run_id"])
    op.create_table(
        "orchestration_approval_requests",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "run_id", sa.String(36), sa.ForeignKey("orchestration_runs.id"), nullable=False
        ),
        sa.Column(
            "step_id", sa.String(36), sa.ForeignKey("orchestration_steps.id"), nullable=False
        ),
        sa.Column(
            "application_id", sa.String(36), sa.ForeignKey("applications.id"), nullable=False
        ),
        sa.Column("approval_kind", sa.String(40), nullable=False),
        sa.Column("subject_kind", sa.String(40), nullable=False),
        sa.Column("subject_id", sa.String(64), nullable=False),
        sa.Column("subject_fingerprint", sa.String(64)),
        sa.Column("delegated", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("resolution_path", sa.String(300)),
        sa.Column("state", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("summary", sa.String(500), nullable=False),
        sa.Column("details", sa.JSON(), nullable=False),
        _ts("requested_at", False),
        _ts("expires_at"),
        _ts("resolved_at"),
        sa.Column("resolved_by", sa.String(120)),
        sa.UniqueConstraint(
            "step_id", "approval_kind", "subject_id", name="uq_orchestration_approval_subject"
        ),
    )
    op.create_table(
        "orchestration_events",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "run_id", sa.String(36), sa.ForeignKey("orchestration_runs.id"), nullable=False
        ),
        sa.Column("step_id", sa.String(36), sa.ForeignKey("orchestration_steps.id")),
        sa.Column("event_type", sa.String(60), nullable=False),
        sa.Column("message", sa.String(500), nullable=False),
        sa.Column("details", sa.JSON(), nullable=False),
        _ts("created_at", False),
    )
    op.create_index("ix_orchestration_events_run", "orchestration_events", ["run_id"])
    op.create_table(
        "orchestration_resource_locks",
        sa.Column("resource_key", sa.String(200), primary_key=True),
        sa.Column("resource_kind", sa.String(40), nullable=False),
        sa.Column("owner_run_id", sa.String(36)),
        sa.Column("owner_step_id", sa.String(36)),
        sa.Column("state", sa.String(16), nullable=False, server_default="released"),
        sa.Column("lease_generation", sa.Integer(), nullable=False, server_default="0"),
        _ts("expires_at"),
        _ts("updated_at", False),
    )
    op.create_table(
        "orchestration_cost_reservations",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "run_id", sa.String(36), sa.ForeignKey("orchestration_runs.id"), nullable=False
        ),
        sa.Column(
            "step_id", sa.String(36), sa.ForeignKey("orchestration_steps.id"), nullable=False
        ),
        sa.Column(
            "application_id", sa.String(36), sa.ForeignKey("applications.id"), nullable=False
        ),
        sa.Column("operation_key", sa.String(80), nullable=False),
        sa.Column("provider", sa.String(40), nullable=False),
        sa.Column("model", sa.String(100), nullable=False),
        sa.Column("estimated_usd", sa.Float(), nullable=False, server_default="0"),
        sa.Column("reported_usd", sa.Float()),
        sa.Column("cost_is_estimate", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("state", sa.String(16), nullable=False, server_default="requested"),
        sa.Column("ai_generation_job_id", sa.String(36)),
        sa.Column("authorized_by", sa.String(120)),
        _ts("authorized_at"),
        _ts("created_at", False),
        _ts("settled_at"),
        sa.UniqueConstraint("step_id", "operation_key", name="uq_orchestration_cost_operation"),
    )
    op.create_table(
        "orchestration_checkpoints",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "run_id", sa.String(36), sa.ForeignKey("orchestration_runs.id"), nullable=False
        ),
        sa.Column(
            "step_id", sa.String(36), sa.ForeignKey("orchestration_steps.id"), nullable=False
        ),
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column("label", sa.String(120), nullable=False),
        sa.Column("state_snapshot", sa.JSON(), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        _ts("created_at", False),
        sa.UniqueConstraint("step_id", "sequence", name="uq_orchestration_checkpoint_sequence"),
    )


def downgrade() -> None:
    raise RuntimeError(
        "Downgrading orchestration and browser-safety state is disabled to prevent loss of "
        "workflow, approval and reconciliation evidence."
    )
