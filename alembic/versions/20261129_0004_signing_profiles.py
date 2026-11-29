"""Add per-application signing profiles and approval records."""

import sqlalchemy as sa

from alembic import op

revision = "20261129_0004"
down_revision = "20261129_0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "signing_profiles",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "application_id", sa.String(36), sa.ForeignKey("applications.id"), nullable=False
        ),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("keystore_path", sa.String(1024)),
        sa.Column("key_alias", sa.String(255), nullable=False),
        sa.Column("store_password_env", sa.String(128), nullable=False),
        sa.Column("key_password_env", sa.String(128), nullable=False),
        sa.Column("certificate_sha256", sa.String(64)),
        sa.Column("expected_upload_certificate_sha256", sa.String(64)),
        sa.Column("test_only", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("key_generation_approved_at", sa.DateTime(timezone=True)),
        sa.Column("key_generation_approved_by", sa.String(120)),
        sa.Column("production_approved_at", sa.DateTime(timezone=True)),
        sa.Column("production_approved_by", sa.String(120)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("application_id", "name", name="uq_signing_profile_app_name"),
    )
    with op.batch_alter_table("build_jobs") as batch:
        batch.add_column(sa.Column("signing_profile_id", sa.String(36)))
        batch.create_foreign_key(
            "fk_build_jobs_signing_profile_id_signing_profiles",
            "signing_profiles",
            ["signing_profile_id"],
            ["id"],
        )


def downgrade() -> None:
    raise RuntimeError("Signing and build records are retained; destructive downgrade is disabled")
