"""Activity and audit history with database-side filtering and keyset pagination.

Every source is queried with its application scope, category, search text and cursor
applied in SQL, joined to its owning application in the same statement (no per-row
lookups), and limited to ``limit + 1`` rows. The sources are then merged by
``(timestamp, record id)``, which gives an exact global order across sources: the cursor
returned with a page is the key of its last record, and the next page continues strictly
after it, so records are never skipped or repeated while new activity arrives.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import String, and_, cast, false, or_, select, true
from sqlalchemy.orm import Session

from backend.database.models import (
    AIGenerationJob,
    AnalysisJob,
    Application,
    AssetApproval,
    AssetVersion,
    BrowserActionAttempt,
    BrowserJob,
    BuildJob,
    ComplianceApproval,
    ComplianceReport,
    OrchestrationAgentExecution,
    OrchestrationEvent,
    OrchestrationRun,
    ReconciliationRecord,
    SanitizedAuditLog,
    StoreListingApproval,
    StoreListingVersion,
)
from backend.security.secrets import redact_secrets

CATEGORIES = (
    "application",
    "workflow",
    "agent",
    "build",
    "ai_generation",
    "approval",
    "publishing",
    "browser",
    "reconciliation",
    "failure",
    "recovery",
)
FAILURE_EVENTS = ("step_failed", "step_retry_scheduled")
RECOVERY_EVENTS = (
    "lease_recovered",
    "stale_result_discarded",
    "outputs_invalidated",
    "step_cancelling",
)


class CursorError(ValueError):
    pass


def encode_cursor(at: str, record_id: str) -> str:
    return base64.urlsafe_b64encode(json.dumps([at, record_id]).encode()).decode().rstrip("=")


def decode_cursor(value: str) -> tuple[datetime, str]:
    try:
        padded = value + "=" * (-len(value) % 4)
        at, record_id = json.loads(base64.urlsafe_b64decode(padded.encode()))
        moment = datetime.fromisoformat(at)
        if not isinstance(record_id, str) or len(record_id) > 200:
            raise ValueError
    except (ValueError, TypeError, json.JSONDecodeError) as exc:
        raise CursorError("Invalid activity cursor") from exc
    return (moment if moment.tzinfo else moment.replace(tzinfo=UTC)), record_id


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat()


def event_category(event_type: str) -> tuple[str, str]:
    if event_type in FAILURE_EVENTS:
        return "failure", "error" if event_type == "step_failed" else "warning"
    if event_type in RECOVERY_EVENTS:
        return "recovery", "warning"
    if event_type.startswith("approval_") or event_type == "manual_retry":
        return "approval", "info"
    return "workflow", "info"


def audit_category(action: str) -> str:
    if action.startswith("console_") and "reconciliation" not in action:
        return "browser"
    if "reconcil" in action:
        return "reconciliation"
    return "publishing"


@dataclass(frozen=True)
class Source:
    key: str
    categories: tuple[str, ...]
    build: Callable[[], object]  # select(...) with labelled columns: at, rid, app
    at: object  # the ordering column
    rid: object  # the row id column
    app: object  # the application id column
    text: tuple  # searchable columns
    static_text: str  # literal words always present in this source's summaries
    category_filter: Callable[[str], object] | None
    render: Callable[[object], dict]


def _sources() -> list[Source]:
    run_app = OrchestrationRun.application_id
    return [
        Source(
            "event",
            ("workflow", "failure", "recovery", "approval"),
            lambda: select(OrchestrationEvent, run_app.label("app")).join(
                OrchestrationRun, OrchestrationRun.id == OrchestrationEvent.run_id
            ),
            OrchestrationEvent.created_at,
            OrchestrationEvent.id,
            run_app,
            (OrchestrationEvent.message, OrchestrationEvent.event_type),
            "",
            lambda category: {
                "failure": OrchestrationEvent.event_type.in_(FAILURE_EVENTS),
                "recovery": OrchestrationEvent.event_type.in_(RECOVERY_EVENTS),
                "approval": or_(
                    OrchestrationEvent.event_type.like("approval\\_%", escape="\\"),
                    OrchestrationEvent.event_type == "manual_retry",
                ),
                "workflow": and_(
                    OrchestrationEvent.event_type.not_in(FAILURE_EVENTS + RECOVERY_EVENTS),
                    OrchestrationEvent.event_type.not_like("approval\\_%", escape="\\"),
                    OrchestrationEvent.event_type != "manual_retry",
                ),
            }.get(category, false()),
            lambda row: dict(
                zip(("category", "severity"), event_category(row[0].event_type), strict=True),
                kind=row[0].event_type,
                summary=row[0].message,
                ref=("workflow_run", row[0].run_id),
            ),
        ),
        Source(
            "execution",
            ("agent",),
            lambda: select(OrchestrationAgentExecution, run_app.label("app")).join(
                OrchestrationRun, OrchestrationRun.id == OrchestrationAgentExecution.run_id
            ),
            OrchestrationAgentExecution.started_at,
            OrchestrationAgentExecution.id,
            run_app,
            (OrchestrationAgentExecution.agent_key, OrchestrationAgentExecution.outcome),
            "attempt",
            None,
            lambda row: {
                "category": "agent",
                "kind": row[0].agent_key,
                "severity": "error" if row[0].outcome in {"failed", "unknown"} else "info",
                "summary": f"{row[0].agent_key} attempt {row[0].attempt_number}: {row[0].outcome}"
                + (f" ({row[0].duration_ms} ms)" if row[0].duration_ms else "")
                + (" [simulated]" if row[0].simulated else ""),
                "ref": ("workflow_run", row[0].run_id),
            },
        ),
        Source(
            "analysis",
            ("application",),
            lambda: select(AnalysisJob, AnalysisJob.application_id.label("app")),
            AnalysisJob.created_at,
            AnalysisJob.id,
            AnalysisJob.application_id,
            (AnalysisJob.status, AnalysisJob.commit_sha),
            "analysis for commit",
            None,
            lambda row: {
                "category": "application",
                "kind": "analysis",
                "severity": "error" if row[0].status == "failed" else "info",
                "summary": f"Analysis {row[0].status} for commit {row[0].commit_sha[:12]}",
                "ref": ("analysis_job", row[0].id),
            },
        ),
        Source(
            "build",
            ("build",),
            lambda: select(BuildJob, BuildJob.application_id.label("app")),
            BuildJob.created_at,
            BuildJob.id,
            BuildJob.application_id,
            (
                BuildJob.status,
                BuildJob.variant,
                BuildJob.build_type,
                BuildJob.error_category,
                BuildJob.commit_sha,
            ),
            "build at",
            None,
            lambda row: {
                "category": "build",
                "kind": "build",
                "severity": "error" if row[0].status == "failed" else "info",
                "summary": f"{row[0].variant} {row[0].build_type.upper()} build {row[0].status} at "
                f"{row[0].commit_sha[:12]}"
                + (f" ({row[0].error_category})" if row[0].error_category else ""),
                "ref": ("build_job", row[0].id),
            },
        ),
        Source(
            "ai",
            ("ai_generation",),
            lambda: select(AIGenerationJob, AIGenerationJob.application_id.label("app")),
            AIGenerationJob.created_at,
            AIGenerationJob.id,
            AIGenerationJob.application_id,
            (AIGenerationJob.status, AIGenerationJob.model, AIGenerationJob.mode),
            "generation cost estimate",
            None,
            lambda row: {
                "category": "ai_generation",
                "kind": "listing_generation",
                "severity": "error" if row[0].status == "failed" else "info",
                "summary": f"{row[0].mode} generation ({row[0].model}) {row[0].status}; "
                f"cost ${row[0].cost_usd:.4f}" + (" (estimate)" if row[0].cost_is_estimate else ""),
                "ref": ("ai_generation_job", row[0].id),
            },
        ),
        Source(
            "listing_approval",
            ("approval",),
            lambda: select(
                StoreListingApproval,
                StoreListingVersion.locale,
                StoreListingVersion.application_id.label("app"),
            ).join(StoreListingVersion, StoreListingVersion.id == StoreListingApproval.version_id),
            StoreListingApproval.approved_at,
            StoreListingApproval.id,
            StoreListingVersion.application_id,
            (StoreListingVersion.locale, StoreListingApproval.content_sha256),
            "listing approved sha256",
            None,
            lambda row: {
                "category": "approval",
                "kind": "listing_approved",
                "severity": "info",
                "summary": f"{row[1]} listing approved (sha256 {row[0].content_sha256[:12]})",
                "ref": ("listing_version", row[0].version_id),
                "actor": row[0].approved_by,
            },
        ),
        Source(
            "asset_approval",
            ("approval",),
            lambda: select(
                AssetApproval, AssetVersion.kind, AssetVersion.application_id.label("app")
            ).join(AssetVersion, AssetVersion.id == AssetApproval.asset_version_id),
            AssetApproval.created_at,
            AssetApproval.id,
            AssetVersion.application_id,
            (AssetVersion.kind, AssetApproval.sha256),
            "approved sha256",
            None,
            lambda row: {
                "category": "approval",
                "kind": "asset_approved",
                "severity": "info",
                "summary": f"{row[1]} approved (sha256 {row[0].sha256[:12]})",
                "ref": ("asset", row[0].asset_version_id),
                "actor": row[0].approved_by,
            },
        ),
        Source(
            "compliance_approval",
            ("approval",),
            lambda: select(ComplianceApproval, ComplianceReport.application_id.label("app")).join(
                ComplianceReport, ComplianceReport.id == ComplianceApproval.report_id
            ),
            ComplianceApproval.approved_at,
            ComplianceApproval.id,
            ComplianceReport.application_id,
            (),
            "Compliance report approved internally (not a Google Play decision)",
            None,
            lambda row: {
                "category": "approval",
                "kind": "compliance_approved",
                "severity": "info",
                "summary": "Compliance report approved internally (not a Google Play decision)",
                "ref": ("compliance_report", row[0].report_id),
                "actor": row[0].approved_by,
            },
        ),
        Source(
            "audit",
            ("browser", "reconciliation", "publishing"),
            lambda: select(SanitizedAuditLog, SanitizedAuditLog.application_id.label("app")),
            SanitizedAuditLog.created_at,
            SanitizedAuditLog.id,
            SanitizedAuditLog.application_id,
            (SanitizedAuditLog.action, SanitizedAuditLog.state),
            "",
            lambda category: {
                "browser": and_(
                    SanitizedAuditLog.action.like("console\\_%", escape="\\"),
                    SanitizedAuditLog.action.not_like("%reconciliation%"),
                ),
                "reconciliation": and_(
                    SanitizedAuditLog.action.like("%reconcil%"),
                    or_(
                        SanitizedAuditLog.action.not_like("console\\_%", escape="\\"),
                        SanitizedAuditLog.action.like("%reconciliation%"),
                    ),
                ),
                "publishing": and_(
                    SanitizedAuditLog.action.not_like("console\\_%", escape="\\"),
                    SanitizedAuditLog.action.not_like("%reconcil%"),
                ),
            }.get(category, false()),
            lambda row: {
                "category": audit_category(row[0].action),
                "kind": row[0].action,
                "severity": "warning"
                if row[0].state in {"unknown", "unresolved", "blocked"}
                else "info",
                "summary": f"{row[0].action.replace('_', ' ')}: {row[0].state}",
                "ref": ("audit", row[0].id),
                "actor": row[0].actor,
            },
        ),
        Source(
            "browser_attempt",
            ("browser",),
            lambda: select(BrowserActionAttempt, BrowserJob.application_id.label("app")).join(
                BrowserJob, BrowserJob.id == BrowserActionAttempt.job_id
            ),
            BrowserActionAttempt.started_at,
            BrowserActionAttempt.id,
            BrowserJob.application_id,
            (BrowserActionAttempt.action_type, BrowserActionAttempt.state),
            "Browser",
            None,
            lambda row: {
                "category": "browser",
                "kind": row[0].action_type,
                "severity": "error" if row[0].state in {"failed", "unknown"} else "info",
                "summary": f"Browser {row[0].action_type}: {row[0].state}",
                "ref": ("browser_job", row[0].job_id),
            },
        ),
        Source(
            "reconciliation",
            ("reconciliation",),
            lambda: select(ReconciliationRecord, ReconciliationRecord.application_id.label("app")),
            ReconciliationRecord.confirmed_at,
            ReconciliationRecord.id,
            ReconciliationRecord.application_id,
            (ReconciliationRecord.observed_status,),
            "Manual reconciliation lock released",
            None,
            lambda row: {
                "category": "reconciliation",
                "kind": "manual_reconciliation",
                "severity": "warning" if row[0].observed_status == "unresolved" else "info",
                "summary": f"Manual reconciliation: {row[0].observed_status}"
                + (" (lock released)" if row[0].lock_released else ""),
                "ref": ("reconciliation", row[0].id),
                "actor": row[0].confirmed_by,
            },
        ),
    ]


def _like(text: str) -> str:
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def activity_page(
    db: Session,
    *,
    application_id: str | None = None,
    category: str | None = None,
    q: str | None = None,
    limit: int = 100,
    cursor: str | None = None,
) -> dict:
    before = decode_cursor(cursor) if cursor else None
    needle = (q or "").strip().casefold()
    pattern = _like(needle) if needle else None
    name_matches = (
        select(Application.id).where(Application.name.ilike(pattern, escape="\\"))
        if pattern
        else None
    )
    rows: list[tuple[datetime, str, dict]] = []
    for source in _sources():
        if category and category not in source.categories:
            continue
        statement = source.build()
        if application_id:
            statement = statement.where(source.app == application_id)
        if category and source.category_filter is not None:
            statement = statement.where(source.category_filter(category))
        if pattern and needle not in source.static_text.casefold():
            text_match = [
                cast(column, String).ilike(pattern, escape="\\") for column in source.text
            ]
            text_match.append(source.app.in_(name_matches))
            statement = statement.where(or_(*text_match))
        if before is not None:
            at, record_id = before
            prefix, _, raw_id = record_id.partition(":")
            same_time = (
                source.rid < raw_id
                if source.key == prefix
                else true()
                if source.key < prefix
                else false()
            )
            statement = statement.where(or_(source.at < at, and_(source.at == at, same_time)))
        statement = (
            statement.where(source.at.is_not(None))
            .order_by(source.at.desc(), source.rid.desc())
            .limit(limit + 1)
        )
        for row in db.execute(statement):
            record = source.render(row)
            moment = getattr(row[0], source.at.key)
            moment = moment if moment.tzinfo else moment.replace(tzinfo=UTC)
            rows.append((moment, f"{source.key}:{row[0].id}", {**record, "app": row.app}))
    # Global order: newest first; ties by source and id descending (matches the SQL order).
    rows.sort(
        key=lambda item: (item[0], item[1].split(":", 1)[0], item[1].split(":", 1)[1]), reverse=True
    )
    names = dict(db.execute(select(Application.id, Application.name)).all())
    records = []
    for moment, record_id, item in rows[: limit + 1]:
        ref_type, ref_id = item.get("ref") or (None, None)
        records.append(
            {
                "id": record_id,
                "at": _iso(moment),
                "category": item["category"],
                "kind": item["kind"],
                "application_id": item["app"],
                "application": names.get(item["app"]),
                "summary": redact_secrets(str(item["summary"]), limit=400),
                "severity": item["severity"],
                "ref": {"type": ref_type, "id": ref_id} if ref_id else None,
                "actor": item.get("actor"),
            }
        )
    has_more = len(records) > limit
    records = records[:limit]
    next_cursor = (
        encode_cursor(records[-1]["at"], records[-1]["id"]) if has_more and records else None
    )
    return {"records": records, "next_cursor": next_cursor}
