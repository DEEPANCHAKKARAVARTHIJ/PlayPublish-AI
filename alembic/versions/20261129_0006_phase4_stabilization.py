"""Add immutable listing provenance and generation reservation ownership."""

import hashlib
import json

import sqlalchemy as sa

from alembic import op

revision = "20261129_0006"
down_revision = "20261129_0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("store_listing_versions", sa.Column("application_id", sa.String(36), nullable=True))
    op.add_column("store_listing_versions", sa.Column("source_commit_sha", sa.String(40)))
    op.add_column("store_listing_versions", sa.Column("analysis_report_id", sa.String(36)))
    op.add_column("store_listing_versions", sa.Column("confirmed_facts_snapshot", sa.JSON(), nullable=False, server_default="{}"))
    op.add_column("store_listing_versions", sa.Column("provider", sa.String(32), nullable=False, server_default="mock"))
    op.add_column("store_listing_versions", sa.Column("model", sa.String(100), nullable=False, server_default="mock"))
    op.add_column("store_listing_versions", sa.Column("prompt_version", sa.String(32), nullable=False, server_default="1.0"))
    op.add_column("store_listing_versions", sa.Column("content_sha256", sa.String(64), nullable=False, server_default=""))
    op.add_column("store_listing_approvals", sa.Column("content_sha256", sa.String(64), nullable=False, server_default=""))
    op.add_column("ai_generation_jobs", sa.Column("idempotency_key", sa.String(128)))
    op.add_column("ai_generation_jobs", sa.Column("request_fingerprint", sa.String(64)))
    op.create_index("uq_ai_generation_idempotency", "ai_generation_jobs", ["idempotency_key"], unique=True)
    op.add_column("ai_generation_jobs", sa.Column("reservation_usd", sa.Float(), nullable=False, server_default="0"))
    op.add_column("ai_generation_jobs", sa.Column("reservation_month", sa.String(7)))
    op.add_column("ai_generation_jobs", sa.Column("reservation_owner", sa.String(36)))
    op.add_column("ai_generation_jobs", sa.Column("reservation_expires_at", sa.DateTime(timezone=True)))
    op.add_column("ai_generation_jobs", sa.Column("usage_reported", sa.Boolean(), nullable=False, server_default=sa.false()))

    connection = op.get_bind()
    versions = sa.table(
        "store_listing_versions",
        sa.column("id", sa.String), sa.column("draft_id", sa.String), sa.column("job_id", sa.String),
        sa.column("content", sa.JSON), sa.column("locale", sa.String), sa.column("application_id", sa.String),
        sa.column("source_commit_sha", sa.String), sa.column("analysis_report_id", sa.String),
        sa.column("confirmed_facts_snapshot", sa.JSON), sa.column("provider", sa.String),
        sa.column("model", sa.String), sa.column("prompt_version", sa.String), sa.column("content_sha256", sa.String),
    )
    drafts = sa.table(
        "store_listing_drafts", sa.column("id", sa.String), sa.column("application_id", sa.String),
        sa.column("source_commit_sha", sa.String), sa.column("analysis_report_id", sa.String),
        sa.column("profile_id", sa.String), sa.column("model", sa.String), sa.column("prompt_version", sa.String),
    )
    profiles = sa.table("game_profiles", sa.column("id", sa.String), sa.column("facts", sa.JSON))
    jobs = sa.table("ai_generation_jobs", sa.column("id", sa.String), sa.column("mode", sa.String), sa.column("model", sa.String), sa.column("prompt_version", sa.String))
    for row in connection.execute(sa.select(versions.c.id, versions.c.draft_id, versions.c.job_id, versions.c.content)):
        draft = connection.execute(sa.select(drafts).where(drafts.c.id == row.draft_id)).mappings().first()
        job = connection.execute(sa.select(jobs).where(jobs.c.id == row.job_id)).mappings().first() if row.job_id else None
        profile = connection.execute(sa.select(profiles).where(profiles.c.id == draft["profile_id"])).mappings().first() if draft else None
        content = row.content or {}
        digest = hashlib.sha256(json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
        connection.execute(versions.update().where(versions.c.id == row.id).values(
            application_id=draft["application_id"] if draft else None,
            source_commit_sha=draft["source_commit_sha"] if draft else None,
            analysis_report_id=draft["analysis_report_id"] if draft else None,
            confirmed_facts_snapshot=profile["facts"] if profile else {},
            provider=job["mode"] if job else "mock", model=job["model"] if job else "mock",
            prompt_version=job["prompt_version"] if job else "1.0", content_sha256=digest,
        ))
    approvals = sa.table("store_listing_approvals", sa.column("version_id", sa.String), sa.column("content_sha256", sa.String))
    for row in connection.execute(sa.select(approvals.c.version_id)):
        version = connection.execute(sa.select(versions.c.content_sha256).where(versions.c.id == row.version_id)).first()
        if version:
            connection.execute(approvals.update().where(approvals.c.version_id == row.version_id).values(content_sha256=version[0]))
    with op.batch_alter_table("store_listing_versions") as batch:
        batch.alter_column("application_id", existing_type=sa.String(36), nullable=False)
        batch.create_foreign_key("fk_listing_version_application_id", "applications", ["application_id"], ["id"])
        batch.create_foreign_key("fk_listing_version_analysis_report_id", "analysis_reports", ["analysis_report_id"], ["id"])


def downgrade() -> None:
    raise RuntimeError("Listing provenance and generation accounting are retained; downgrade disabled")
