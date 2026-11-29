"""Initial persistent workflow schema and legacy Phase 1 adoption.

Revision ID: 20261129_0001
Revises:
"""

import sqlalchemy as sa
from sqlalchemy import inspect

from alembic import op

revision = "20261129_0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    existing = set(inspect(bind).get_table_names())
    if "applications" not in existing:
        op.create_table(
            "applications",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("name", sa.String(120), nullable=False),
            sa.Column("repository_url", sa.String(500), nullable=False),
            sa.Column("package_name", sa.String(255)),
            sa.Column("version_name", sa.String(80)),
            sa.Column("version_code", sa.Integer()),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
    if "workflow_runs" not in existing:
        op.create_table(
            "workflow_runs",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column(
                "application_id", sa.String(36), sa.ForeignKey("applications.id"), nullable=False
            ),
            sa.Column("kind", sa.String(80), nullable=False),
            sa.Column("mode", sa.String(32), nullable=False),
            sa.Column("status", sa.String(32), nullable=False),
            sa.Column("current_step", sa.String(80)),
            sa.Column("idempotency_key", sa.String(160), nullable=False),
            sa.Column("attempt_count", sa.Integer(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.UniqueConstraint(
                "application_id", "idempotency_key", name="uq_workflow_app_idempotency"
            ),
        )
    else:
        unique_constraints = inspect(bind).get_unique_constraints("workflow_runs")
        has_scoped_key = any(
            constraint.get("column_names") == ["application_id", "idempotency_key"]
            for constraint in unique_constraints
        )
        if not has_scoped_key:
            with op.batch_alter_table("workflow_runs") as batch:
                for constraint in unique_constraints:
                    if constraint.get("column_names") == ["idempotency_key"]:
                        batch.drop_constraint(constraint["name"], type_="unique")
                batch.create_unique_constraint(
                    "uq_workflow_app_idempotency", ["application_id", "idempotency_key"]
                )
    if "workflow_steps" not in existing:
        op.create_table(
            "workflow_steps",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column(
                "workflow_id", sa.String(36), sa.ForeignKey("workflow_runs.id"), nullable=False
            ),
            sa.Column("order_index", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("name", sa.String(80), nullable=False),
            sa.Column("status", sa.String(32), nullable=False),
            sa.Column("output", sa.JSON()),
            sa.Column("error", sa.Text()),
            sa.Column("completed_at", sa.DateTime(timezone=True)),
            sa.UniqueConstraint("workflow_id", "name", name="uq_workflow_step_name"),
        )
    elif "order_index" not in {
        column["name"] for column in inspect(bind).get_columns("workflow_steps")
    }:
        op.add_column(
            "workflow_steps",
            sa.Column("order_index", sa.Integer(), nullable=False, server_default="0"),
        )
        op.execute(
            """UPDATE workflow_steps SET order_index = CASE name
               WHEN 'analyze_project' THEN 0
               WHEN 'build_bundle' THEN 1
               WHEN 'validate_compliance' THEN 2
               WHEN 'prepare_release' THEN 3
               ELSE 100 END"""
        )
    if "approvals" not in existing:
        op.create_table(
            "approvals",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column(
                "workflow_id", sa.String(36), sa.ForeignKey("workflow_runs.id"), nullable=False
            ),
            sa.Column("kind", sa.String(80), nullable=False),
            sa.Column("status", sa.String(24), nullable=False),
            sa.Column("summary", sa.Text(), nullable=False),
            sa.Column("decided_by", sa.String(120)),
            sa.Column("decided_at", sa.DateTime(timezone=True)),
        )
    if "workflow_events" not in existing:
        op.create_table(
            "workflow_events",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column(
                "workflow_id", sa.String(36), sa.ForeignKey("workflow_runs.id"), nullable=False
            ),
            sa.Column("event_type", sa.String(80), nullable=False),
            sa.Column("message", sa.Text(), nullable=False),
            sa.Column("details", sa.JSON()),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )


def downgrade() -> None:
    raise RuntimeError(
        "The initial schema migration preserves Phase 1 data and cannot be downgraded safely"
    )
