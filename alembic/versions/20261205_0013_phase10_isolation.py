"""Isolate simulated applications and bind AI cost authorizations to exact inputs."""

import sqlalchemy as sa

from alembic import op

revision = "20261205_0013"
down_revision = "20261205_0012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("applications") as batch:
        batch.add_column(
            sa.Column("simulated", sa.Boolean(), nullable=False, server_default=sa.false())
        )
    with op.batch_alter_table("orchestration_cost_reservations") as batch:
        batch.add_column(sa.Column("commit_sha", sa.String(40)))
        batch.add_column(sa.Column("input_fingerprint", sa.String(64)))
        batch.add_column(sa.Column("max_cost_usd", sa.Float()))
    # Phase 9 authorizations were not bound to a commit or inputs; they can never be reused.
    op.execute(
        "UPDATE orchestration_cost_reservations SET state = 'released' "
        "WHERE state IN ('requested', 'authorized')"
    )


def downgrade() -> None:
    raise RuntimeError("Downgrading simulated isolation and cost bindings is disabled.")
