"""Single-use publishing approvals and manifest asset order."""

import sqlalchemy as sa

from alembic import op

revision = "20261206_0016"
down_revision = "20261206_0015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("publishing_approvals") as batch:
        # The job that consumed this approval; an approval authorizes exactly one operation.
        batch.add_column(sa.Column("consumed_by_job_id", sa.String(36)))


def downgrade() -> None:
    with op.batch_alter_table("publishing_approvals") as batch:
        batch.drop_column("consumed_by_job_id")
