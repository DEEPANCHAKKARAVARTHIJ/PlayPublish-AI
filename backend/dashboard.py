"""Read-only aggregation endpoints for the unified dashboard.

Everything here is derived from existing persistent records and existing readiness
checks. No metric is estimated or invented, no secret value or private key path is
returned, and nothing here changes state.
"""

from __future__ import annotations

import json
import shutil
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from sqlalchemy import case, func, select, text
from sqlalchemy.orm import Session

from backend.activity import CATEGORIES, CursorError, activity_page
from backend.api.auth import current_user
from backend.database.db import get_db
from backend.database.models import (
    ORCHESTRATION_ACTIVE_RUN_STATES,
    AIUsageMonth,
    AIUsageRecord,
    AnalysisJob,
    AnalysisReport,
    Application,
    AssetVersion,
    BrowserJob,
    BrowserSession,
    BuildArtifact,
    BuildJob,
    ComplianceApproval,
    ComplianceReport,
    GooglePlayConnection,
    OrchestrationApprovalRequest,
    OrchestrationRun,
    PlayConsolePackageLease,
    PublishingJob,
    ReleaseManifest,
    RepositoryConnection,
    SigningProfile,
    StoreListingVersion,
)
from backend.security.secrets import redact_secrets
from backend.settings import settings

EXPORT_LIMIT = 10_000
router = APIRouter()
READY_COMPLIANCE = {"ready_for_submission_review", "approved_internally"}
_CACHE: dict[str, tuple[float, object]] = {}
_CACHE_LOCK = threading.Lock()


def _cached(key: str, seconds: float, producer: Callable[[], object]) -> object:
    """Expensive host probes (subprocesses) are cached briefly to keep polling cheap."""
    now = time.monotonic()
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if hit and now - hit[0] < seconds:
            return hit[1]
    value = producer()
    with _CACHE_LOCK:
        _CACHE[key] = (now, value)
    return value


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.isoformat()


def _count(db: Session, model, *conditions) -> int:
    return db.scalar(select(func.count()).select_from(model).where(*conditions)) or 0


def _adb() -> dict:
    from backend.api.routes import detect_adb_devices

    try:
        readiness = detect_adb_devices()
    except Exception:  # noqa: BLE001 - probe failures are reported as unavailable
        return {"adb_available": False, "devices": []}
    return {
        "adb_available": bool(readiness.get("adb_path")),
        "devices": [
            {"serial": item.get("serial"), "profile": item.get("profile"), "disposable": item.get("disposable")}
            for item in readiness.get("devices", [])
        ],
    }


def _browser() -> dict:
    from backend.console_agent import browser_readiness

    try:
        data = browser_readiness()
    except Exception:  # noqa: BLE001
        return {"playwright_available": False, "browser_binary_available": False}
    return {
        "playwright_available": bool(data.get("playwright_available")),
        "browser_binary_available": bool(data.get("browser_binary_available")),
        "visible_browser_available": bool(data.get("visible_browser_available")),
    }


def _workers(request: Request) -> list[dict]:
    names = {
        "analysis_worker": "Analysis",
        "build_worker": "Build",
        "publishing_worker": "Publishing",
        "capture_worker": "Screenshot capture",
        "console_browser_worker": "Play Console browser",
        "orchestration_worker": "Orchestration",
    }
    result = []
    for attribute, label in names.items():
        worker = getattr(request.app.state, attribute, None)
        threads = []
        if worker is not None:
            for name in ("thread", "_thread"):
                if isinstance(getattr(worker, name, None), threading.Thread):
                    threads.append(getattr(worker, name))
            threads.extend(item for item in getattr(worker, "threads", []) if isinstance(item, threading.Thread))
        alive = bool(threads) and all(item.is_alive() for item in threads)
        result.append(
            {
                "id": attribute,
                "label": label,
                "state": "running" if alive else ("stopped" if worker is not None else "not_started"),
                "threads": len(threads),
            }
        )
    return result


def _latest(db: Session, model, *conditions, order=None):
    return db.scalar(select(model).where(*conditions).order_by((order or model.created_at).desc()).limit(1))


def _latest_by_app(db: Session, model, app_ids: list[str], *conditions) -> dict:
    """Newest row per application in two statements (no per-application queries)."""
    if not app_ids:
        return {}
    newest = (
        select(model.application_id, func.max(model.created_at).label("at"))
        .where(model.application_id.in_(app_ids), *conditions)
        .group_by(model.application_id)
        .subquery()
    )
    rows = db.scalars(
        select(model)
        .join(
            newest,
            (model.application_id == newest.c.application_id) & (model.created_at == newest.c.at),
        )
        .where(*conditions)
    )
    return {row.application_id: row for row in rows}


def _summary_context(db: Session, apps: list[Application]) -> dict:
    from backend.api.routes import real_evidence_filter

    ids = [app.id for app in apps]
    real_ids = [app.id for app in apps if not app.simulated]
    simulated_ids = [app.id for app in apps if app.simulated]
    reports = _latest_by_app(db, AnalysisReport, simulated_ids)
    if real_ids:
        reports.update(
            _latest_by_app(db, AnalysisReport, real_ids, real_evidence_filter(SimpleNamespace(simulated=False)))
        )
    compliance = _latest_by_app(db, ComplianceReport, ids)
    approved_reports = set(
        db.scalars(
            select(ComplianceApproval.report_id).where(
                ComplianceApproval.report_id.in_([row.id for row in compliance.values()])
            )
        )
    ) if compliance else set()
    asset_counts: dict[str, list[int]] = {}
    approved = AssetVersion.approved_sha256 == AssetVersion.sha256
    for app_id, total, approved_count in db.execute(
        select(
            AssetVersion.application_id,
            func.count(AssetVersion.id),
            func.sum(case((approved, 1), else_=0)),
        )
        .where(AssetVersion.application_id.in_(ids))
        .group_by(AssetVersion.application_id)
    ):
        asset_counts[app_id] = [int(total or 0), int(approved_count or 0)]
    icons = _latest_by_app(db, AssetVersion, ids, AssetVersion.kind == "icon", approved)
    return {
        "analysis_jobs": _latest_by_app(db, AnalysisJob, ids),
        "reports": reports,
        "builds": _latest_by_app(db, BuildJob, ids),
        "listings": _latest_by_app(db, StoreListingVersion, ids),
        "compliance": compliance,
        "approved_reports": approved_reports,
        "manifests": _latest_by_app(db, ReleaseManifest, ids),
        "runs": _latest_by_app(db, OrchestrationRun, ids),
        "connections": {
            row.application_id: row
            for row in db.scalars(
                select(GooglePlayConnection).where(GooglePlayConnection.application_id.in_(ids))
            )
        },
        "repositories": {
            row.application_id: row
            for row in db.scalars(
                select(RepositoryConnection).where(RepositoryConnection.application_id.in_(ids))
            )
        },
        "assets": asset_counts,
        "icons": icons,
    }


def _application_summary(db: Session, app: Application, context: dict | None = None) -> dict:
    context = context or _summary_context(db, [app])
    analysis_job = context["analysis_jobs"].get(app.id)
    report = context["reports"].get(app.id)
    summary = (report.summary or {}).get("summary", {}) if report else {}

    def fact(key: str):
        item = summary.get(key)
        return item.get("value") if isinstance(item, dict) else None

    build = context["builds"].get(app.id)
    listing = context["listings"].get(app.id)
    total_assets, approved_assets = context["assets"].get(app.id, [0, 0])
    icon = context["icons"].get(app.id)
    compliance = context["compliance"].get(app.id)
    compliance_approved = bool(compliance and compliance.id in context["approved_reports"])
    manifest = context["manifests"].get(app.id)
    run = context["runs"].get(app.id)
    connection = context["connections"].get(app.id)
    repository = context["repositories"].get(app.id)
    if manifest:
        readiness = "manifest_prepared"
    elif run and (run.readiness or {}).get("complete"):
        readiness = "simulation_complete" if run.simulated else "ready_for_release_review"
    elif run and run.state in ORCHESTRATION_ACTIVE_RUN_STATES:
        readiness = "in_preparation"
    else:
        readiness = "not_started"
    return {
        "id": app.id,
        "name": app.name,
        "simulated": bool(app.simulated),
        "repository_url": app.repository_url,
        "repository_validated": repository is not None and repository.visibility != "simulated",
        "package_name": app.package_name or fact("application_id"),
        "current_commit": report.commit_sha if report else (analysis_job.commit_sha if analysis_job else None),
        "version_code": fact("version_code"),
        "version_name": fact("version_name"),
        "icon_asset_id": icon.id if icon else None,
        "analysis": {"status": analysis_job.status if analysis_job else "not_started"},
        "build": {
            "status": build.status if build else "not_started",
            "variant": build.variant if build else None,
            "commit_sha": build.commit_sha if build else None,
        },
        "listing": {
            "status": "approved" if listing and listing.approved_at else ("draft" if listing else "not_started"),
            "locale": listing.locale if listing else None,
        },
        "assets": {"approved": approved_assets, "total": total_assets},
        "compliance": {
            "status": "approved" if compliance_approved else (compliance.readiness if compliance else "not_started"),
            "missing": len((compliance.readiness_details or {}).get("missing", [])) if compliance else None,
        },
        "publishing": {
            "connection": connection.status if connection else "not_configured",
            "mode": connection.mode if connection else settings.google_play_mode,
            "manifest_id": manifest.id if manifest else None,
        },
        "release_readiness": readiness,
        "latest_workflow": {"id": run.id, "state": run.state, "simulated": run.simulated} if run else None,
        "created_at": _iso(app.created_at),
    }


@router.get("/applications/summaries")
def application_summaries(db: Session = Depends(get_db), _: str = Depends(current_user)) -> list[dict]:
    apps = list(db.scalars(select(Application).order_by(Application.created_at.desc())))
    context = _summary_context(db, apps)
    return [_application_summary(db, app, context) for app in apps]


@router.get("/applications/{application_id}/summary")
def application_summary(application_id: str, db: Session = Depends(get_db), _: str = Depends(current_user)) -> dict:
    app = db.get(Application, application_id)
    if app is None:
        raise HTTPException(status_code=404, detail="Application not found")
    return _application_summary(db, app)


@router.get("/overview")
def overview(request: Request, db: Session = Depends(get_db), _: str = Depends(current_user)) -> dict:
    from backend.listings import month_key
    apps = list(db.scalars(select(Application)))
    month = db.get(AIUsageMonth, month_key())
    pending_workflow = _count(db, OrchestrationApprovalRequest, OrchestrationApprovalRequest.state == "pending")
    # Same four conditions as the approval center's independent items, counted in SQL.
    independent = (
        _count(
            db, SigningProfile, SigningProfile.test_only.is_(False),
            SigningProfile.production_approved_at.is_(None),
        )
        + _count(
            db, BrowserJob, BrowserJob.execution_mode == "live",
            BrowserJob.state.in_(("prepared", "awaiting_reapproval")),
        )
        + _count(db, BrowserJob, BrowserJob.state == "unknown")
        + _count(db, PublishingJob, PublishingJob.state.in_(("unknown", "blocked")))
    )
    artifacts_awaiting = 0
    for artifact in db.scalars(
        select(BuildArtifact).join(BuildJob, BuildArtifact.job_id == BuildJob.id).where(BuildJob.status == "completed")
    ):
        validation = artifact.validation or {}
        if validation.get("structural_validation") != "passed" or (
            artifact.artifact_type == "aab" and validation.get("bundletool_validation") != "passed"
        ):
            artifacts_awaiting += 1
    blockers = []
    latest_reports = _latest_by_app(db, ComplianceReport, [app.id for app in apps])
    approved_ids = set(
        db.scalars(
            select(ComplianceApproval.report_id).where(
                ComplianceApproval.report_id.in_([row.id for row in latest_reports.values()])
            )
        )
    ) if latest_reports else set()
    for app in apps:
        report = latest_reports.get(app.id)
        approved = report and report.id in approved_ids
        if report and not approved and report.readiness not in READY_COMPLIANCE:
            blockers.append(
                {
                    "application_id": app.id,
                    "application": app.name,
                    "readiness": report.readiness,
                    "missing": len((report.readiness_details or {}).get("missing", [])),
                }
            )
    manifests = _count(db, ReleaseManifest)
    approved_manifests = _count(db, ReleaseManifest, ReleaseManifest.approved_at.is_not(None))
    adb = _cached("adb", 30, _adb)
    browser = _cached("browser", 120, _browser)
    return {
        "generated_at": datetime.now(UTC).isoformat(),
        "applications": {
            "total": len(apps),
            "simulated": sum(1 for app in apps if app.simulated),
            "real": sum(1 for app in apps if not app.simulated),
            "link": "#/applications",
        },
        "workflows": {
            "active": _count(db, OrchestrationRun, OrchestrationRun.state.in_(ORCHESTRATION_ACTIVE_RUN_STATES)),
            "completed": _count(db, OrchestrationRun, OrchestrationRun.state == "completed"),
            "failed": _count(db, OrchestrationRun, OrchestrationRun.state == "failed"),
            "waiting_approval": _count(db, OrchestrationRun, OrchestrationRun.state == "waiting_approval"),
            "link": "#/workflows",
        },
        "builds": {
            "queued": _count(db, BuildJob, BuildJob.status == "queued"),
            "running": _count(db, BuildJob, BuildJob.status == "running"),
            "artifacts_awaiting_validation": artifacts_awaiting,
            "real_android_acceptance": "unverified",
            "link": "#/builds",
        },
        "approvals": {
            "workflow_pending": pending_workflow,
            "independent_pending": independent,
            "total": pending_workflow + independent,
            "link": "#/approvals",
        },
        "compliance": {"blocked_applications": len(blockers), "blockers": blockers[:10], "link": "#/compliance"},
        "publishing": {
            "manifests": manifests,
            "approved_manifests": approved_manifests,
            "verified_connections": _count(db, GooglePlayConnection, GooglePlayConnection.status == "verified"),
            "uncertain_operations": _count(db, PublishingJob, PublishingJob.state.in_(("unknown", "blocked"))),
            "blocked_package_locks": _count(db, PlayConsolePackageLease, PlayConsolePackageLease.state == "blocked"),
            "live_publishing_verified": False,
            "link": "#/publishing",
        },
        "ai": {
            "mode": settings.ai_mode,
            "month": month_key(),
            "budget_usd": settings.ai_monthly_budget_usd,
            "reserved_usd": month.reserved_usd if month else 0.0,
            "spent_usd": month.spent_usd if month else 0.0,
            "generations_this_month": _count(db, AIUsageRecord, AIUsageRecord.month == month_key()),
            "link": "#/settings",
        },
        "workers": _workers(request),
        "devices": {**adb, "link": "#/settings"},
        "browser": {
            **browser,
            "live_enabled": settings.console_browser_live_enabled,
            "active_sessions": _count(
                db, BrowserSession, BrowserSession.state.in_(("queued", "starting", "active", "manual_auth_required"))
            ),
            "link": "#/play-console",
        },
        "recent_activity": activity_records(db, limit=12),
    }


# ------------------------------------------------------------------ environment readiness

STATES = ("not_configured", "configured", "tested", "independently_verified")


def _item(item_id: str, label: str, state: str, detail: str, instructions: str, **extra) -> dict:
    assert state in STATES
    return {"id": item_id, "label": label, "state": state, "detail": detail, "instructions": instructions, **extra}


def _disk_free(path: str) -> int | None:
    target = Path(path).expanduser().resolve()
    while not target.exists() and target.parent != target:
        target = target.parent
    try:
        return shutil.disk_usage(target).free // (1024 * 1024)
    except OSError:
        return None


@router.get("/environment/readiness")
def environment_readiness(
    request: Request, db: Session = Depends(get_db), _: str = Depends(current_user)
) -> dict:
    from backend.builds.environment import detect_environment
    from backend.integrations.github import token_is_configured

    env = _cached("build-environment", 60, detect_environment)
    adb = _cached("adb", 30, _adb)
    browser = _cached("browser", 120, _browser)
    worker = env.get("docker_worker", {}) if isinstance(env, dict) else {}
    validated_repos = _count(db, RepositoryConnection, RepositoryConnection.visibility != "simulated")
    completed_builds = _count(db, BuildJob, BuildJob.status == "completed")
    profiles = list(db.scalars(select(SigningProfile)))
    production = [item for item in profiles if item.production_approved_at and not item.test_only]
    emulators = [item for item in adb.get("devices", []) if item.get("profile") == "emulator"]
    openai_used = _count(db, AIUsageRecord, AIUsageRecord.mode == "openai")
    verified_play = _count(db, GooglePlayConnection, GooglePlayConnection.status == "verified")
    live_browser_jobs = _count(db, BrowserJob, BrowserJob.execution_mode == "live", BrowserJob.state == "completed")
    try:
        revision = db.execute(text("SELECT version_num FROM alembic_version")).scalar()
    except Exception:  # noqa: BLE001
        revision = None
    dialect = db.get_bind().dialect.name
    items = [
        _item(
            "github", "GitHub credentials",
            "tested" if validated_repos else ("configured" if token_is_configured() else "not_configured"),
            f"{'Token configured' if token_is_configured() else 'No token (public repositories only)'}; "
            f"{validated_repos} repository connection(s) validated through the application",
            "Set GITHUB_TOKEN in the backend .env to a fine-grained, read-only Contents and Metadata token.",
        ),
        _item(
            "java", "Java runtime",
            "configured" if (env.get("java") or {}).get("available") else "not_configured",
            f"Host JDK {(env.get('java') or {}).get('version') or 'not detected'}",
            "Builds use the trusted worker image's JDK; a host JDK is only needed for signing tools.",
        ),
        _item(
            "android_sdk", "Android SDK",
            "configured" if (env.get("android_sdk") or {}).get("available") else "not_configured",
            "Platforms: " + (", ".join((env.get("android_sdk") or {}).get("platform_versions", [])) or "none detected"),
            "Provide the SDK inside the administrator-provisioned build worker image; the application never installs SDK packages.",
        ),
        _item(
            "docker", "Docker",
            "configured" if worker.get("docker_available") else "not_configured",
            "Docker CLI available" if worker.get("docker_available") else "Docker CLI not found on the backend host",
            "Run the backend on a trusted host with Docker; the Compose API container intentionally has no Docker socket.",
        ),
        _item(
            "build_worker", "Trusted build worker",
            "tested" if completed_builds and settings.build_worker_image else ("configured" if settings.build_worker_image else "not_configured"),
            f"Worker image {'configured (digest pinned)' if settings.build_worker_image else 'not configured'}; {completed_builds} completed build(s). Real Android acceptance: unverified.",
            "Set BUILD_WORKER_IMAGE to a digest-pinned image built from build-worker/ (see build-worker/README.md).",
        ),
        _item(
            "validator", "Independent validator",
            "configured" if settings.build_validator_image else "not_configured",
            "Validator image configured" if settings.build_validator_image else "Validator image not configured",
            "Set BUILD_VALIDATOR_IMAGE to the trusted, digest-pinned artifact-validator image.",
        ),
        _item(
            "signing", "Signing profiles",
            "tested" if production else ("configured" if profiles else "not_configured"),
            f"{len(profiles)} profile(s), {len(production)} production-approved non-test profile(s)",
            "Create an app-specific signing profile, import or generate a keystore, and approve production signing.",
        ),
        _item(
            "adb", "ADB",
            "tested" if adb.get("devices") else ("configured" if adb.get("adb_available") else "not_configured"),
            f"{'ADB available' if adb.get('adb_available') else 'ADB not found'}; {len(adb.get('devices', []))} device(s) online",
            "Install Android platform-tools on the backend host and connect a disposable emulator.",
        ),
        _item(
            "emulator", "Emulator",
            "configured" if emulators else "not_configured",
            f"{len(emulators)} emulator(s) online",
            "Start a disposable Android emulator; physical devices need explicit confirmation per capture.",
        ),
        _item(
            "playwright", "Playwright browser",
            "tested" if live_browser_jobs else (
                "configured" if browser.get("browser_binary_available") else "not_configured"
            ),
            f"Library {'installed' if browser.get('playwright_available') else 'not installed'}; browser binary "
            f"{'available' if browser.get('browser_binary_available') else 'not available'}; live mode "
            f"{'enabled' if settings.console_browser_live_enabled else 'disabled'}",
            "pip install -e '.[browser]' and install Chromium only after operator approval; live mode needs CONSOLE_BROWSER_LIVE_ENABLED=true.",
        ),
        _item(
            "openai", "OpenAI API",
            "tested" if openai_used else ("configured" if settings.ai_mode == "openai" and settings.openai_api_key else "not_configured"),
            f"AI mode {settings.ai_mode}; API key {'configured' if settings.openai_api_key else 'not configured'}; "
            f"model {settings.openai_model or 'not set'}. Live generation is unverified unless tested.",
            "Set AI_MODE=openai, OPENAI_API_KEY and OPENAI_MODEL in the backend .env; keep budgets configured.",
        ),
        _item(
            "google_play", "Google Play API",
            "tested" if verified_play else ("configured" if settings.google_play_mode != "mock" else "not_configured"),
            f"Mode {settings.google_play_mode}; {verified_play} verified connection(s). No live publishing has been verified.",
            "Live mode needs GOOGLE_PLAY_MODE=live, GOOGLE_PLAY_LIVE_TEST_PACKAGES and an approved connection test.",
        ),
        _item(
            "storage", "Storage",
            "configured",
            "Free space: "
            + ", ".join(
                f"{name} {_disk_free(path) if _disk_free(path) is not None else '?'} MB"
                for name, path in (
                    ("builds", settings.build_artifact_dir),
                    ("assets", settings.creative_asset_dir),
                    ("orchestration", settings.orchestration_storage_dir),
                )
            ),
            "Keep storage directories on persistent volumes (Docker Compose uses /data).",
        ),
        _item(
            "database", "Database",
            "tested" if revision else "configured",
            f"{dialect} at migration {revision or 'unknown'}",
            "SQLite is the default; set DATABASE_URL for PostgreSQL.",
        ),
    ]
    workers = _workers(request)
    running = sum(1 for item in workers if item["state"] == "running")
    items.append(
        _item(
            "workers", "Worker processes",
            "tested" if running == len(workers) else ("configured" if running else "not_configured"),
            f"{running} of {len(workers)} background workers running",
            "Workers start with the API; restart the API if a worker stopped.",
            workers=workers,
        )
    )
    return {
        "items": items,
        "states": list(STATES),
        "note": (
            "Independently verified requires evidence from a real external acceptance run; "
            "no integration has reached that state yet."
        ),
    }


# ------------------------------------------------------------------ activity and audit

def activity_records(
    db: Session,
    *,
    application_id: str | None = None,
    category: str | None = None,
    q: str | None = None,
    limit: int = 100,
) -> list[dict]:
    return activity_page(db, application_id=application_id, category=category, q=q, limit=limit)[
        "records"
    ]


@router.get("/activity")
def activity(
    application_id: str | None = Query(default=None, max_length=36),
    category: str | None = Query(default=None, max_length=40),
    q: str | None = Query(default=None, max_length=120),
    limit: int = Query(default=100, ge=1, le=500),
    cursor: str | None = Query(default=None, max_length=400),
    db: Session = Depends(get_db),
    _: str = Depends(current_user),
) -> dict:
    if category and category not in CATEGORIES:
        raise HTTPException(status_code=422, detail="Unknown activity category")
    try:
        page = activity_page(
            db, application_id=application_id, category=category, q=q, limit=limit, cursor=cursor
        )
    except CursorError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {**page, "categories": list(CATEGORIES)}


@router.get("/activity/export")
def export_activity(
    format: Literal["json", "text"] = "json",
    application_id: str | None = Query(default=None, max_length=36),
    category: str | None = Query(default=None, max_length=40),
    q: str | None = Query(default=None, max_length=120),
    db: Session = Depends(get_db),
    _: str = Depends(current_user),
):
    if category and category not in CATEGORIES:
        raise HTTPException(status_code=422, detail="Unknown activity category")
    # Exports page through the full history (bounded) instead of one in-memory window.
    records: list[dict] = []
    cursor = None
    while len(records) < EXPORT_LIMIT:
        page = activity_page(
            db, application_id=application_id, category=category, q=q, limit=500, cursor=cursor
        )
        records.extend(page["records"])
        cursor = page["next_cursor"]
        if not cursor:
            break
    records = records[:EXPORT_LIMIT]
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    notice = (
        "Sanitized PlayPublish AI audit export. Record identifiers, states and summaries only; "
        "no credentials, tokens, keystores, private key paths or repository source."
    )
    if format == "text":
        lines = [notice, f"Exported {datetime.now(UTC).isoformat()}", ""]
        for item in records:
            lines.append(
                f"{item['at']}  [{item['category']}/{item['severity']}]  {item['application'] or '-'}  {item['summary']}"
            )
        return PlainTextResponse(
            "\n".join(lines) + "\n",
            headers={"Content-Disposition": f'attachment; filename="playpublish-audit-{stamp}.txt"'},
        )
    body = json.loads(redact_secrets(json.dumps({"notice": notice, "records": records}), limit=5_000_000))
    return JSONResponse(body, headers={"Content-Disposition": f'attachment; filename="playpublish-audit-{stamp}.json"'})
