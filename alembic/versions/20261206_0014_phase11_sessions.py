"""Server-side sessions and shared login rate limits."""

import sqlalchemy as sa

from alembic import op

revision = "20261206_0014"
down_revision = "20261205_0013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "auth_sessions",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("username", sa.String(120), nullable=False),
        sa.Column("client_ip", sa.String(64)),
        sa.Column("created_at", sa.DateTime(timezone=True)),
        sa.Column("last_seen_at", sa.DateTime(timezone=True)),
        sa.Column("idle_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("absolute_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("rotated_at", sa.DateTime(timezone=True)),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.Column("revoked_reason", sa.String(40)),
    )
    op.create_index("ix_auth_sessions_username", "auth_sessions", ["username"])
    op.create_index("ix_auth_sessions_absolute_expiry", "auth_sessions", ["absolute_expires_at"])
    op.create_table(
        "auth_rate_limits",
        sa.Column("bucket", sa.String(80), primary_key=True),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("window_started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("window_ends_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_auth_rate_limits_window_end", "auth_rate_limits", ["window_ends_at"])


def downgrade() -> None:
    op.drop_index("ix_auth_rate_limits_window_end", "auth_rate_limits")
    op.drop_table("auth_rate_limits")
    op.drop_index("ix_auth_sessions_absolute_expiry", "auth_sessions")
    op.drop_index("ix_auth_sessions_username", "auth_sessions")
    op.drop_table("auth_sessions")
