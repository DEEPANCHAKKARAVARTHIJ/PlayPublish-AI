"""Add versioned compliance preparation records."""

import sqlalchemy as sa

from alembic import op

revision = "20261129_0008"
down_revision = "20261129_0007"
branch_labels = None
depends_on = None


def _child(name: str, *extra: sa.Column, unique: tuple[str, ...] = ()) -> None:
    op.create_table(
        name,
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("report_id", sa.String(36), sa.ForeignKey("compliance_reports.id"), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("updated_by", sa.String(120), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        *extra,
        *( [sa.UniqueConstraint(*unique)] if unique else [] ),
    )


def upgrade() -> None:
    op.create_table(
        "policy_sources",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("url", sa.String(1000), nullable=False),
        sa.Column("title", sa.String(300), nullable=False),
        sa.Column("retrieved_date", sa.String(10), nullable=False),
        sa.Column("policy_version", sa.String(100)),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.UniqueConstraint("url", "retrieved_date", name="uq_policy_source_retrieval"),
    )
    op.create_table(
        "compliance_reports",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("application_id", sa.String(36), sa.ForeignKey("applications.id"), nullable=False),
        sa.Column("commit_sha", sa.String(40)),
        sa.Column("build_artifact_sha256", sa.String(64)),
        sa.Column("analysis_report_id", sa.String(36), sa.ForeignKey("analysis_reports.id")),
        sa.Column("confirmed_facts_sha256", sa.String(64), nullable=False),
        sa.Column("evidence_fingerprint", sa.String(64), nullable=False),
        sa.Column("readiness", sa.String(40), nullable=False),
        sa.Column("readiness_details", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_by", sa.String(120), nullable=False),
    )
    op.create_index("ix_compliance_report_app_commit", "compliance_reports", ["application_id", "commit_sha", "created_at"])
    op.create_table(
        "compliance_evidence_snapshots",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("report_id", sa.String(36), sa.ForeignKey("compliance_reports.id"), nullable=False),
        sa.Column("category", sa.String(64), nullable=False),
        sa.Column("value", sa.Text(), nullable=False),
        sa.Column("source_file", sa.String(1024)),
        sa.Column("evidence", sa.Text(), nullable=False),
        sa.Column("confidence", sa.String(16), nullable=False),
        sa.Column("verification_status", sa.String(24), nullable=False),
    )
    op.create_index("ix_compliance_evidence_report", "compliance_evidence_snapshots", ["report_id"])
    op.create_table(
        "compliance_finding_records",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("report_id", sa.String(36), sa.ForeignKey("compliance_reports.id"), nullable=False),
        sa.Column("code", sa.String(64), nullable=False),
        sa.Column("severity", sa.String(16), nullable=False),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("evidence", sa.JSON(), nullable=False),
    )
    op.create_index("ix_compliance_finding_report", "compliance_finding_records", ["report_id"])
    op.create_table(
        "developer_confirmations",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("report_id", sa.String(36), sa.ForeignKey("compliance_reports.id"), nullable=False),
        sa.Column("fact_key", sa.String(120), nullable=False),
        sa.Column("value", sa.JSON(), nullable=False),
        sa.Column("confirmed_by", sa.String(120), nullable=False),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("report_id", "fact_key", name="uq_compliance_confirmation_fact"),
    )
    op.create_table(
        "compliance_approvals",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("report_id", sa.String(36), sa.ForeignKey("compliance_reports.id"), nullable=False),
        sa.Column("evidence_fingerprint", sa.String(64), nullable=False),
        sa.Column("approved_by", sa.String(120), nullable=False),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("report_id", name="uq_compliance_approval_report"),
    )
    child = lambda table, unique: _child(table, unique=unique)
    child("data_safety_drafts", ("report_id",))
    child("target_audience_questionnaires", ("report_id",))
    child("content_rating_drafts", ("report_id",))
    child("app_access_declarations", ("report_id",))
    _child("privacy_policy_versions", sa.Column("version_number", sa.Integer(), nullable=False), sa.Column("content_markdown", sa.Text(), nullable=False), unique=("report_id", "version_number"))
    _child("sdk_disclosure_records", sa.Column("sdk_name", sa.String(200), nullable=False), unique=("report_id", "sdk_name"))
    _child("data_collection_declarations", sa.Column("data_category", sa.String(100), nullable=False), unique=("report_id", "data_category"))


def downgrade() -> None:
    raise RuntimeError("Compliance evidence and approvals are retained; downgrade disabled")

