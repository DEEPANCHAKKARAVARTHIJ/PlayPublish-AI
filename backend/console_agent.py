"""Approval-bound, visible Play Console browser assistance.

All browser actions are schema-validated and use semantic locators. Page text is
untrusted evidence; the agent never executes page or model-provided JavaScript.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from backend.api.auth import current_user
from backend.builds.artifacts import belongs_to_build, verified_path
from backend.compliance import _current_report_fingerprint, _report_json
from backend.database.db import get_db
from backend.database.models import (
    Application,
    AssetVersion,
    BrowserActionAttempt,
    BrowserApproval,
    BrowserJob,
    BrowserPageEvidence,
    BrowserProfile,
    BrowserSession,
    BuildArtifact,
    BuildJob,
    ComplianceApproval,
    ComplianceReport,
    GooglePlayConnection,
    GooglePlayPackageLock,
    ManualInterventionRequest,
    PlayConsolePackageLease,
    ReconciliationRecord,
    ReleaseManifest,
    SanitizedAuditLog,
    StoreListingApproval,
    StoreListingVersion,
    utc_now,
)
from backend.publishing import (
    _fresh_manifest,
    _iso,
    _manifest,
)
from backend.security.secrets import contains_secret_material, redact_secrets
from backend.settings import settings

router = APIRouter()
PLAY_ORIGIN = "https://play.google.com"
AUTH_ORIGIN = "https://accounts.google.com"
TESTING_SOURCE = "https://support.google.com/googleplay/android-developer/answer/14151465?hl=en"
SUPPORTED_WORKFLOWS = {
    "application_registration",
    "compliance",
    "store_listing",
    "reconciliation",
    "testing_assistance",
}
SUPPORTED_ACTIONS = {
    "navigate",
    "inspect_page",
    "find_field",
    "fill_text",
    "select_option",
    "upload_artifact",
    "wait_for_state",
    "capture_evidence",
    "request_developer_confirmation",
    "manual_intervention",
}
SENSITIVE_LABEL = re.compile(
    r"password|passcode|otp|one.?time|recovery|secret|token|cookie|credential|legal|attest|declaration|certif|terms|agree|rating",
    re.IGNORECASE,
)
EMAIL_PATTERN = re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.IGNORECASE)
PHONE_PATTERN = re.compile(r"(?<!\w)(?:\+?\d[\d ()-]{7,}\d)(?!\w)")
PROFILE_EMAIL_PATTERN = re.compile(r"^[^\s@]{1,128}@[^\s@.]{1,128}(?:\.[^\s@.]{2,63})+$")


class ProfileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=100)
    selected_account_label: str = Field(min_length=1, max_length=100)


class SessionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    profile_id: str = Field(min_length=1, max_length=36)
    package_name: str = Field(min_length=3, max_length=255)
    mode: str = Field(pattern="^(mock|dry_run|live)$")
    authorize_visible_browser: bool
    deadline_seconds: int = Field(default=600, ge=30, le=3600)


class AccountConfirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_email: str = Field(min_length=3, max_length=254)
    confirm_selected_account: bool


class BrowserAction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: str = Field(min_length=3, max_length=40)
    url: str | None = Field(default=None, max_length=1000)
    label: str | None = Field(default=None, max_length=160)
    value: str | None = Field(default=None, max_length=5000)
    option: str | None = Field(default=None, max_length=200)
    artifact_id: str | None = Field(default=None, max_length=36)
    asset_id: str | None = Field(default=None, max_length=36)
    expected_text: str | None = Field(default=None, max_length=300)
    timeout_ms: int | None = Field(default=None, ge=100, le=30000)
    message: str | None = Field(default=None, max_length=500)
    evidence_path: str | None = Field(default=None, max_length=240)


class JobPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(min_length=1, max_length=36)
    workflow_type: str = Field(
        pattern="^(application_registration|compliance|store_listing|reconciliation|testing_assistance)$"
    )
    mode: str = Field(pattern="^(mock|dry_run|live)$")
    manifest_id: str | None = Field(default=None, max_length=36)
    compliance_report_id: str | None = Field(default=None, max_length=36)
    metadata: dict = Field(default_factory=dict, max_length=40)
    actions: list[BrowserAction] = Field(min_length=1, max_length=50)
    deadline_seconds: int = Field(default=600, ge=30, le=3600)


class BrowserApprovalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    developer_authorized: bool


class InterventionResolution(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: str = Field(pattern="^(continue|cancel|manual_action_completed)$")
    developer_confirmed: bool


class TestingStatusRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_type: str = Field(pattern="^(personal|organization|unknown)$")
    account_created_at: datetime | None = None
    internal_test_status: str = Field(pattern="^(unknown|not_started|in_progress|complete)$")
    closed_test_status: str = Field(pattern="^(unknown|not_started|in_progress|complete)$")
    verified_tester_count: int | None = Field(default=None, ge=0, le=10000)
    continuous_opt_in_days: int | None = Field(default=None, ge=0, le=3650)
    production_access_status: str = Field(
        pattern="^(unknown|not_available|eligible|granted|denied)$"
    )
    evidence_note: str | None = Field(default=None, max_length=2000)
    developer_confirmed: bool


class BrowserReconciliationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    package_name: str = Field(min_length=3, max_length=255)
    manifest_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    observed_status: str = Field(pattern="^(manifest_matches|no_change_confirmed|unresolved)$")
    evidence_note: str = Field(min_length=20, max_length=2000)
    evidence_ids: list[str] = Field(default_factory=list, max_length=10)
    confirm_package_lock_release: bool
    developer_confirmed: bool


def _canonical(value: object) -> str:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def _hash(value: object) -> str:
    return hashlib.sha256(_canonical(value).encode()).hexdigest()


def _app(db: Session, application_id: str) -> Application:
    row = db.get(Application, application_id)
    if not row:
        raise HTTPException(status_code=404, detail="Application not found")
    return row


def _profile_json(row: BrowserProfile) -> dict:
    return {
        "id": row.id,
        "application_id": row.application_id,
        "name": row.name,
        "selected_account_label": row.selected_account_label,
        "account_verified": bool(row.account_identity_hash),
        "state": row.state,
        "created_at": _iso(row.created_at),
    }


def _session_json(row: BrowserSession) -> dict:
    return {
        "id": row.id,
        "profile_id": row.profile_id,
        "package_name": row.package_name,
        "mode": row.execution_mode,
        "state": row.state,
        "current_origin": row.current_origin,
        "browser_available": bool(row.browser_version),
        "account_verified": bool(row.account_identity_hash),
        "last_health_check_at": _iso(row.last_health_check_at),
        "last_error_code": row.last_error_code,
        "deadline_at": _iso(row.deadline_at),
        "created_at": _iso(row.created_at),
    }


def _job_json(row: BrowserJob) -> dict:
    return {
        "id": row.id,
        "session_id": row.session_id,
        "workflow_type": row.workflow_type,
        "package_name": row.package_name,
        "mode": row.execution_mode,
        "manifest_id": row.manifest_id,
        "state": row.state,
        "progress": row.progress,
        "error_code": row.error_code,
        "next_action_index": row.next_action_index,
        "plan_fingerprint": row.plan_fingerprint,
        "deadline_at": _iso(row.deadline_at),
        "created_at": _iso(row.created_at),
    }


def _clean_text(value: str, limit: int = 8000) -> str:
    value = EMAIL_PATTERN.sub("[redacted-email]", value)
    value = PHONE_PATTERN.sub("[redacted-number]", value)
    return redact_secrets(value, limit=limit)


def _safe_console_url(url: str, *, allow_auth: bool = False) -> tuple[str, str]:
    try:
        parsed = urlsplit(url)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Console navigation URL is invalid") from exc
    host = (parsed.hostname or "").casefold()
    try:
        port = parsed.port
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Console navigation URL is invalid") from exc
    if parsed.scheme != "https" or port not in (None, 443) or parsed.username or parsed.password:
        raise HTTPException(
            status_code=422, detail="Only HTTPS Play Console navigation is supported"
        )
    if host == "play.google.com" and (
        parsed.path == "/console" or parsed.path.startswith("/console/")
    ):
        return PLAY_ORIGIN, parsed.path
    if allow_auth and host == "accounts.google.com":
        return AUTH_ORIGIN, parsed.path
    raise HTTPException(
        status_code=422,
        detail="Navigation is restricted to the Play Console and explicit Google authentication flow",
    )


def _validate_action_shape(action: BrowserAction, index: int) -> dict:
    data = action.model_dump(exclude_none=True)
    kind = data.get("action")
    if kind not in SUPPORTED_ACTIONS:
        raise HTTPException(status_code=422, detail=f"Action {index}: unsupported browser action")
    allowed = {
        "navigate": {"action", "url"},
        "inspect_page": {"action"},
        "find_field": {"action", "label"},
        "fill_text": {"action", "label", "value", "evidence_path"},
        "select_option": {"action", "label", "option"},
        "upload_artifact": {"action", "label", "artifact_id", "asset_id"},
        "wait_for_state": {"action", "expected_text", "timeout_ms"},
        "capture_evidence": {"action"},
        "request_developer_confirmation": {"action", "message"},
        "manual_intervention": {"action", "message"},
    }[kind]
    if set(data) != allowed:
        raise HTTPException(
            status_code=422,
            detail=f"Action {index}: required fields are missing or unsupported fields were supplied",
        )
    if kind == "navigate":
        _safe_console_url(data["url"])
        if urlsplit(data["url"]).query or urlsplit(data["url"]).fragment:
            raise HTTPException(
                status_code=422,
                detail=f"Action {index}: query strings and fragments are not accepted in navigation plans",
            )
    if kind in {"find_field", "fill_text", "select_option", "upload_artifact"}:
        label = data.get("label", "").strip()
        if not label or SENSITIVE_LABEL.search(label):
            raise HTTPException(
                status_code=422,
                detail=f"Action {index}: sensitive or empty form labels are not allowed",
            )
        data["label"] = label
    if kind == "fill_text" and (
        not data["value"].strip() or contains_secret_material(data["value"])
    ):
        raise HTTPException(
            status_code=422,
            detail=f"Action {index}: empty values and credential-like content are not allowed",
        )
    if kind == "select_option" and not data["option"].strip():
        raise HTTPException(status_code=422, detail=f"Action {index}: select an explicit option")
    if (
        kind in {"request_developer_confirmation", "manual_intervention"}
        and not data.get("message", "").strip()
    ):
        raise HTTPException(
            status_code=422, detail=f"Action {index}: a clear developer-facing reason is required"
        )
    return data


def _path_value(value: object, path: str) -> object:
    if not re.fullmatch(r"(?:confirmations|questionnaires)(?:\.[a-zA-Z0-9_-]{1,80}){1,5}", path):
        raise HTTPException(
            status_code=422,
            detail="Compliance evidence path is not an allowlisted structured field",
        )
    selected = value
    for part in path.split("."):
        if not isinstance(selected, dict) or part not in selected:
            raise HTTPException(status_code=409, detail="Selected compliance evidence is unknown")
        selected = selected[part]
    if selected in (None, "", "unknown", "unverified"):
        raise HTTPException(status_code=409, detail="Selected compliance answer is unresolved")
    return selected


def _validate_evidence_sources(
    db: Session,
    app_id: str,
    workflow: str,
    metadata: dict,
    actions: list[dict],
    manifest: ReleaseManifest | None,
    compliance_id: str | None,
) -> None:
    if workflow in {"reconciliation", "testing_assistance"} and any(
        action["action"] in {"fill_text", "select_option", "upload_artifact"}
        for action in actions
    ):
        raise HTTPException(
            status_code=422,
            detail="Testing assistance and Console reconciliation workflows are read-only; complete tester activity and form changes manually",
        )
    if workflow == "application_registration":
        if set(metadata) != {"name", "default_language", "application_type", "pricing"}:
            raise HTTPException(
                status_code=422,
                detail="Application registration preview requires name, default language, app/game type, and free/paid choice",
            )
        if metadata["application_type"] not in {"app", "game"} or metadata["pricing"] not in {
            "free",
            "paid",
        }:
            raise HTTPException(
                status_code=422, detail="App/game and free/paid choices must be explicit"
            )
        if any(not isinstance(metadata[key], str) or not metadata[key].strip() for key in metadata):
            raise HTTPException(
                status_code=422, detail="Application registration values cannot be empty"
            )
        if any(action["action"] == "upload_artifact" for action in actions):
            raise HTTPException(
                status_code=422, detail="Application registration cannot upload an unbound artifact"
            )
        fields = {
            "metadata.name": metadata["name"],
            "metadata.default_language": metadata["default_language"],
            "metadata.application_type": metadata["application_type"],
            "metadata.pricing": metadata["pricing"],
        }
        for action in actions:
            if (
                action["action"] == "fill_text"
                and fields.get(action.get("evidence_path")) != action["value"]
            ):
                raise HTTPException(
                    status_code=409,
                    detail="Application registration field differs from the reviewable setup preview",
                )
            if action["action"] == "select_option" and action["option"] not in fields.values():
                raise HTTPException(
                    status_code=409,
                    detail="App type and free/paid selection must match the approved setup preview",
                )
        return
    if workflow in {"store_listing", "reconciliation"} and not manifest:
        raise HTTPException(
            status_code=422, detail="This workflow requires an immutable release manifest"
        )
    if workflow == "store_listing" and manifest:
        listing = db.get(StoreListingVersion, manifest.listing_version_id)
        approval = (
            db.scalar(
                select(StoreListingApproval).where(StoreListingApproval.version_id == listing.id)
            )
            if listing
            else None
        )
        if (
            not listing
            or not approval
            or listing.application_id != app_id
            or not listing.provenance_verified
            or approval.content_sha256 != listing.content_sha256
        ):
            raise HTTPException(
                status_code=409,
                detail="Store listing assistance requires the currently approved manifest listing",
            )
        listing_values = {
            "category": listing.content.get("category"),
            "tags": listing.content.get("tags"),
        }
        for action in actions:
            if action["action"] == "fill_text":
                field = action["evidence_path"]
                if field in {"title", "short_description", "full_description"}:
                    raise HTTPException(
                        status_code=422,
                        detail="Store text fields are managed through the Publishing API and cannot be browser-filled",
                    )
                if field not in listing_values or action["value"] != listing_values[field]:
                    raise HTTPException(
                        status_code=409,
                        detail="Unsupported Console listing value must exactly match the approved manifest snapshot",
                    )
            if action["action"] == "select_option":
                if action.get("label", "").casefold() not in {"category", "tags"}:
                    raise HTTPException(
                        status_code=422,
                        detail="Browser listing assistance is limited to category or tag fields unsupported by the Publishing API",
                    )
                approved_value = listing_values.get(action["label"].casefold())
                approved_options = approved_value if isinstance(approved_value, list) else [approved_value]
                if action["option"] not in approved_options:
                    raise HTTPException(
                        status_code=409,
                        detail="Console category or tag option must exactly match the approved manifest snapshot",
                    )
            if action["action"] == "upload_artifact" and action.get("asset_id") not in set(
                manifest.creative_asset_ids or []
            ):
                raise HTTPException(
                    status_code=409,
                    detail="Uploaded creative asset is not included in the release manifest",
                )
    if workflow == "compliance":
        report = db.get(ComplianceReport, compliance_id) if compliance_id else None
        approval = (
            db.scalar(
                select(ComplianceApproval).where(ComplianceApproval.report_id == compliance_id)
            )
            if report
            else None
        )
        if not report or report.application_id != app_id or not approval:
            raise HTTPException(
                status_code=409,
                detail="Compliance assistance requires an internally approved Phase 6 snapshot",
            )
        live_fingerprint = _current_report_fingerprint(db, report)
        if approval.evidence_fingerprint != live_fingerprint:
            raise HTTPException(
                status_code=409, detail="Compliance snapshot changed after its internal approval"
            )
        snapshot = _report_json(db, report)
        if not snapshot.get("approved_internally") or snapshot.get("approval_stale"):
            raise HTTPException(
                status_code=409, detail="Compliance snapshot is not currently approved and ready"
            )
        for action in actions:
            if action["action"] == "fill_text":
                field = action["evidence_path"]
                selected = _path_value(
                    {
                        "confirmations": snapshot.get("confirmations", {}),
                        "questionnaires": snapshot.get("questionnaires", {}),
                    },
                    field,
                )
                text_value = (
                    "yes" if selected is True else "no" if selected is False else str(selected)
                )
                if action["value"] != text_value:
                    raise HTTPException(
                        status_code=409,
                        detail="Form value differs from the explicitly confirmed compliance snapshot",
                    )
            if action["action"] == "select_option":
                raise HTTPException(
                    status_code=422,
                    detail="Legal and compliance declarations require manual review and cannot be selected automatically",
                )
            if action["action"] == "upload_artifact":
                raise HTTPException(
                    status_code=422, detail="Compliance workflows do not upload app artifacts"
                )


def browser_readiness() -> dict:
    playwright_available = importlib.util.find_spec("playwright") is not None
    if playwright_available:
        try:
            from playwright.sync_api import sync_playwright

            with sync_playwright() as playwright:
                executable_present = Path(playwright.chromium.executable_path).is_file()
                browser_version = playwright.chromium.name
        except Exception:  # noqa: BLE001 - detection must not leak runtime paths
            executable_present, browser_version = False, None
    else:
        executable_present, browser_version = False, None
    visible_display = os.name == "nt" or bool(
        os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
    )
    return {
        "playwright_available": playwright_available,
        "browser_binary_available": executable_present,
        "visible_browser_available": bool(
            playwright_available and executable_present and visible_display
        ),
        "detected_browser": browser_version,
        "installation_performed": False,
        "message": "Browser binaries and operating-system dependencies are never installed automatically.",
    }


class PlaywrightRuntime:
    """Visible persistent profile owner. The profile directory may contain auth state and is never exported."""

    def __init__(self):
        self._lock = threading.RLock()
        self._handles: dict[str, tuple[object, object, object]] = {}

    def open(self, session: BrowserSession, profile: BrowserProfile) -> tuple[str, str]:
        if not browser_readiness()["visible_browser_available"]:
            raise RuntimeError("browser_unavailable")
        from playwright.sync_api import sync_playwright

        root = Path(settings.console_browser_profile_dir).resolve()
        directory = (root / profile.profile_key).resolve()
        if not directory.is_relative_to(root):
            raise RuntimeError("profile_path_invalid")
        directory.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(directory, 0o700)
        except OSError:
            pass
        playwright = sync_playwright().start()
        context = None
        try:
            context = playwright.chromium.launch_persistent_context(
                user_data_dir=str(directory),
                headless=False,
                accept_downloads=False,
                timeout=settings.console_browser_timeout_seconds * 1000,
            )
            page = context.pages[0] if context.pages else context.new_page()
            page.set_default_timeout(min(settings.console_browser_timeout_seconds, 30) * 1000)
            context.route("**/*", self._route_request)
            page.goto(
                PLAY_ORIGIN + "/console",
                wait_until="domcontentloaded",
                timeout=min(settings.console_browser_timeout_seconds, 30) * 1000,
            )
            with self._lock:
                self._handles[session.id] = (playwright, context, page)
            return str(getattr(playwright.chromium, "name", "chromium")), page.url
        except Exception:
            if context is not None:
                context.close()
            playwright.stop()
            raise

    @staticmethod
    def _route_request(route) -> None:
        request = route.request
        host = (urlsplit(request.url).hostname or "").casefold()
        if host not in {"play.google.com", "accounts.google.com"}:
            route.abort()
            return
        route.continue_()

    def handle(self, session_id: str):
        with self._lock:
            return self._handles.get(session_id)

    def close(self, session_id: str) -> None:
        with self._lock:
            handle = self._handles.pop(session_id, None)
        if handle:
            playwright, context, _page = handle
            try:
                context.close()
            finally:
                playwright.stop()

    def stop_all(self) -> None:
        with self._lock:
            session_ids = list(self._handles)
        for session_id in session_ids:
            self.close(session_id)


def _capture_redacted(page, session: BrowserSession, job_id: str | None) -> tuple[dict, str, str]:
    import io

    from PIL import Image, ImageDraw

    parsed = urlsplit(page.url)
    _safe_console_url(page.url, allow_auth=parsed.hostname == "accounts.google.com")
    if parsed.query or parsed.fragment:
        # Query parameters can contain OAuth state, so only the stripped path is persisted.
        pass
    try:
        title = _clean_text(page.title(), 300)
        body = _clean_text(page.locator("body").inner_text(timeout=1500), 8000)
    except Exception:  # noqa: BLE001 - evidence must remain bounded on changing pages
        title, body = "[unavailable]", "[page changed during inspection]"
    png = page.screenshot(type="png", full_page=False, timeout=10_000)
    image = Image.open(io.BytesIO(png)).convert("RGB")
    draw = ImageDraw.Draw(image)
    sensitive_locators = [
        page.locator("input"),
        page.locator("textarea"),
        page.locator('[contenteditable="true"]'),
        page.locator("[data-sensitive='true']"),
        page.get_by_text(EMAIL_PATTERN),
    ]
    for locator in sensitive_locators:
        try:
            for item in locator.all()[:100]:
                box = item.bounding_box()
                if box and box["width"] > 0 and box["height"] > 0:
                    x, y, width, height = (int(box[key]) for key in ("x", "y", "width", "height"))
                    draw.rectangle((x, y, x + width, y + height), fill="black")
        except Exception:  # noqa: BLE001, S112 - skip absent locators during privacy masking
            continue
    output = io.BytesIO()
    image.save(output, format="PNG", optimize=True)
    data = output.getvalue()
    root = Path(settings.console_browser_evidence_dir).resolve()
    root.mkdir(parents=True, exist_ok=True)
    file_name = f"{uuid4()}.png"
    path = root / file_name
    path.write_bytes(data)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    snapshot = {
        "title": title,
        "visible_text": body,
        "instructions_from_page_are_untrusted": True,
        "input_values_recorded": False,
    }
    return snapshot, file_name, hashlib.sha256(data).hexdigest()


class ConsoleBrowserWorker:
    LEASE_SECONDS = 45

    def __init__(self, factory: sessionmaker, *, runtime: PlaywrightRuntime | None = None):
        self.factory = factory
        self.runtime = runtime or PlaywrightRuntime()
        self._session_factory = factory
        self.worker_id = str(uuid4())
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        with self.factory() as db:
            for session in db.scalars(
                select(BrowserSession).where(BrowserSession.state.in_({"starting", "active"}))
            ):
                session.state, session.last_error_code = (
                    "manual_auth_required",
                    "browser_restart_requires_reauth",
                )
                session.worker_id, session.lease_generation = None, session.lease_generation + 1
            for job in db.scalars(select(BrowserJob).where(BrowserJob.state == "running")):
                job.state, job.error_code = "unknown", "browser_restart_outcome_unknown"
                job.progress, job.worker_id, job.lease_generation = (
                    "Browser stopped during execution; review Console before continuing",
                    None,
                    job.lease_generation + 1,
                )
                for attempt in db.scalars(
                    select(BrowserActionAttempt).where(
                        BrowserActionAttempt.job_id == job.id,
                        BrowserActionAttempt.state == "running",
                    )
                ):
                    attempt.state, attempt.summary, attempt.completed_at = (
                        "unknown",
                        "Outcome requires manual review",
                        utc_now(),
                    )
                lease = db.get(PlayConsolePackageLease, job.package_name)
                if lease and lease.owner_kind == "browser" and lease.owner_id == job.id:
                    lease.state = "blocked"
            db.commit()
        self._thread = threading.Thread(
            target=self._run, name="console-browser-worker", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)
        self.runtime.stop_all()

    def process_once(self) -> bool:
        return (
            self._recover_stale_jobs()
            or self._close_requested_session()
            or self._expire_sessions()
            or self._start_queued_session()
            or self._process_queued_job()
        )

    def _recover_stale_jobs(self) -> bool:
        now = utc_now()
        with self.factory() as db:
            jobs = list(
                db.scalars(
                    select(BrowserJob).where(
                        BrowserJob.state == "running",
                        BrowserJob.lease_expires_at < now,
                    )
                )
            )
            if not jobs:
                return False
            for job in jobs:
                job.state, job.error_code = "unknown", "browser_worker_lease_expired"
                job.progress = "Browser worker lease expired; inspect Play Console before retrying"
                job.worker_id, job.lease_expires_at = None, None
                for attempt in db.scalars(
                    select(BrowserActionAttempt).where(
                        BrowserActionAttempt.job_id == job.id,
                        BrowserActionAttempt.state == "running",
                    )
                ):
                    attempt.state = "unknown"
                    attempt.summary = "Outcome requires manual review"
                    attempt.completed_at = now
                lease = db.get(PlayConsolePackageLease, job.package_name)
                if lease and lease.owner_kind == "browser" and lease.owner_id == job.id:
                    lease.state = "blocked"
            db.commit()
            return True

    def _expire_sessions(self) -> bool:
        now = utc_now()
        with self.factory() as db:
            rows = list(
                db.scalars(
                    select(BrowserSession).where(
                        BrowserSession.execution_mode == "live",
                        BrowserSession.state.in_({"active", "manual_auth_required"}),
                        BrowserSession.deadline_at <= now,
                    )
                )
            )
            if not rows:
                return False
            for row in rows:
                row.state, row.cancel_requested = "close_requested", True
                row.last_error_code = "browser_session_deadline_exceeded"
            db.commit()
            return True

    def _close_requested_session(self) -> bool:
        with self.factory() as db:
            row = db.scalar(
                select(BrowserSession).where(BrowserSession.state == "close_requested").limit(1)
            )
            if not row:
                return False
            session_id = row.id
        self.runtime.close(session_id)
        with self.factory() as db:
            row = db.get(BrowserSession, session_id)
            if row and row.state == "close_requested":
                row.state, row.closed_at, row.worker_id = "closed", utc_now(), None
                db.commit()
        return True

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                if not self.process_once():
                    self._stop.wait(0.5)
            except Exception:  # noqa: BLE001 - keep worker alive while persisting no upstream detail
                self._stop.wait(1)

    def _start_queued_session(self) -> bool:
        with self.factory() as db:
            row = db.scalar(
                select(BrowserSession)
                .where(BrowserSession.state == "queued")
                .order_by(BrowserSession.created_at)
                .limit(1)
            )
            if not row:
                return False
            generation = row.lease_generation + 1
            changed = db.execute(
                update(BrowserSession)
                .where(BrowserSession.id == row.id, BrowserSession.state == "queued")
                .values(state="starting", worker_id=self.worker_id, lease_generation=generation)
            )
            if changed.rowcount != 1:
                db.rollback()
                return False
            db.commit()
            session_id, profile_id = row.id, row.profile_id
        try:
            with self.factory() as db:
                session, profile = (
                    db.get(BrowserSession, session_id),
                    db.get(BrowserProfile, profile_id),
                )
                if not session or not profile:
                    return True
                browser_version, current_url = self.runtime.open(session, profile)
                current_origin, _path = _safe_console_url(current_url, allow_auth=True)
                session = db.get(BrowserSession, session_id)
                if session and session.lease_generation == generation:
                    session.browser_version, session.current_origin = (
                        browser_version,
                        current_origin,
                    )
                    session.state = (
                        "manual_auth_required" if current_origin == AUTH_ORIGIN else "active"
                    )
                    session.last_health_check_at = utc_now()
                    if current_origin == AUTH_ORIGIN:
                        db.add(
                            ManualInterventionRequest(
                                application_id=session.application_id,
                                session_id=session.id,
                                intervention_type="authentication",
                                message="Sign in manually in the visible Google window. Do not share passwords, MFA codes, or recovery codes with PlayPublish AI.",
                            )
                        )
                db.commit()
        except Exception as exc:  # noqa: BLE001 - no browser runtime detail may leak paths or profile data
            with self.factory() as db:
                session = db.get(BrowserSession, session_id)
                if session and session.lease_generation == generation:
                    session.state = "failed"
                    session.last_error_code = (
                        "browser_unavailable"
                        if str(exc) == "browser_unavailable"
                        else "browser_start_failed"
                    )
                    session.worker_id = None
                    db.commit()
        return True

    def _claim_job(self, job: BrowserJob) -> int | None:
        now = utc_now()
        generation = job.lease_generation + 1
        with self.factory() as db:
            changed = db.execute(
                update(BrowserJob)
                .where(BrowserJob.id == job.id, BrowserJob.state == "queued")
                .values(
                    state="running",
                    worker_id=self.worker_id,
                    lease_generation=generation,
                    lease_expires_at=now + timedelta(seconds=self.LEASE_SECONDS),
                    progress="Executing approved structured browser action plan",
                    updated_at=now,
                )
            )
            if changed.rowcount != 1:
                db.rollback()
                return None
            db.commit()
        return generation

    def _process_queued_job(self) -> bool:
        with self.factory() as db:
            row = db.scalar(
                select(BrowserJob)
                .where(BrowserJob.state == "queued", BrowserJob.execution_mode == "live")
                .order_by(BrowserJob.created_at)
                .limit(1)
            )
            if not row:
                return False
            job_id = row.id
            generation = self._claim_job(row)
            if generation is None:
                return False
            job, session = db.get(BrowserJob, job_id), db.get(BrowserSession, row.session_id)
            if (
                not job
                or not session
                or session.state != "active"
                or not self.runtime.handle(session.id)
            ):
                if job:
                    job.state, job.error_code = "failed", "browser_session_not_active"
                    job.progress = "The visible browser session is not available; reopen it and prepare a fresh approved plan"
                    db.commit()
                return True
            if (
                not settings.console_browser_live_enabled
                or job.account_identity_hash != session.account_identity_hash
            ):
                job.state, job.error_code = "failed", "browser_live_gate_or_account_changed"
                job.progress = "Live browser authorization or selected account changed; prepare a fresh approval"
                db.commit()
                return True
            manifest = db.get(ReleaseManifest, job.manifest_id) if job.manifest_id else None
            if manifest:
                try:
                    _fresh_manifest(db, manifest, "live")
                except HTTPException:
                    job.state, job.error_code = "failed", "release_manifest_stale"
                    db.commit()
                    return True
            approval = db.scalar(
                select(BrowserApproval).where(
                    BrowserApproval.job_id == job.id,
                    BrowserApproval.plan_fingerprint == job.plan_fingerprint,
                )
            )
            if (
                not approval
                or approval.expires_at <= utc_now()
                or not approval.developer_authorized
            ):
                job.state, job.error_code = "failed", "browser_approval_expired"
                db.commit()
                return True
            if any(
                action["action"] in {"fill_text", "select_option", "upload_artifact"}
                for action in job.action_plan
            ) and not self._acquire_package_lease(db, job):
                job.state, job.error_code = "failed", "package_operation_conflict"
                job.progress = "An API edit or another Console operation owns this package; prepare after it is reconciled"
                db.commit()
                return True
            db.commit()
        self._execute_plan(job_id, generation)
        return True

    @staticmethod
    def _acquire_package_lease(db: Session, job: BrowserJob) -> bool:
        if db.scalar(
            select(GooglePlayConnection.active_edit_job_id)
            .where(GooglePlayConnection.application_id == job.application_id)
            .where(GooglePlayConnection.active_edit_job_id.is_not(None))
        ):
            return False
        if db.scalar(
            select(GooglePlayPackageLock.id).where(
                GooglePlayPackageLock.package_name == job.package_name,
                GooglePlayPackageLock.state != "released",
            )
        ):
            return False
        lease = db.get(PlayConsolePackageLease, job.package_name)
        if lease and lease.state != "released":
            return False
        if lease:
            lease.owner_kind, lease.owner_id = "browser", job.id
            lease.account_identity_hash, lease.state = job.account_identity_hash, "held"
        else:
            try:
                with db.begin_nested():
                    db.add(
                        PlayConsolePackageLease(
                            package_name=job.package_name,
                            owner_kind="browser",
                            owner_id=job.id,
                            account_identity_hash=job.account_identity_hash,
                            state="held",
                        )
                    )
                    db.flush()
            except IntegrityError:
                return False
        return True

    def _execute_plan(self, job_id: str, generation: int) -> None:
        with self.factory() as db:
            job = db.get(BrowserJob, job_id)
            session = db.get(BrowserSession, job.session_id) if job else None
            handle = self.runtime.handle(session.id) if session else None
            if not job or not session or not handle:
                return
            _playwright, _context, page = handle
            actions = job.action_plan
            start_index = job.next_action_index
        for index in range(start_index, len(actions)):
            with self.factory() as db:
                job = db.get(BrowserJob, job_id)
                session = db.get(BrowserSession, job.session_id) if job else None
                if (
                    not job
                    or not session
                    or job.lease_generation != generation
                    or job.state != "running"
                ):
                    return
                if job.cancel_requested or utc_now() >= job.deadline_at:
                    self._stop_job(
                        db,
                        job,
                        session,
                        index,
                        "cancelled" if job.cancel_requested else "failed",
                        "browser_cancelled"
                        if job.cancel_requested
                        else "browser_deadline_exceeded",
                    )
                    return
                action = actions[index]
                attempt = BrowserActionAttempt(
                    job_id=job.id,
                    action_index=index,
                    action_type=action["action"],
                    state="running",
                    summary="Action started",
                )
                db.add(attempt)
                db.commit()
                attempt_id = attempt.id
            try:
                if not _safe_runtime_url(page.url):
                    raise RuntimeError("unexpected_origin")
                result = self._execute_action(page, session, job, action)
                with self.factory() as db:
                    job, attempt = (
                        db.get(BrowserJob, job_id),
                        db.get(BrowserActionAttempt, attempt_id),
                    )
                    if not job or job.lease_generation != generation:
                        return
                    if result.get("intervention"):
                        job.state = "awaiting_manual_intervention"
                        job.progress = result["intervention"]["message"]
                        db.add(
                            ManualInterventionRequest(
                                application_id=job.application_id,
                                session_id=job.session_id,
                                job_id=job.id,
                                intervention_type=result["intervention"]["type"],
                                message=result["intervention"]["message"],
                            )
                        )
                        attempt.state, attempt.summary, attempt.completed_at = (
                            "waiting",
                            _clean_text(job.progress, 500),
                            utc_now(),
                        )
                        db.commit()
                        return
                    if result.get("confirmation"):
                        job.state = "awaiting_confirmation"
                        job.progress = result["confirmation"]
                        db.add(
                            ManualInterventionRequest(
                                application_id=job.application_id,
                                session_id=job.session_id,
                                job_id=job.id,
                                intervention_type="developer_confirmation",
                                message=job.progress,
                            )
                        )
                        attempt.state, attempt.summary, attempt.completed_at = (
                            "waiting",
                            _clean_text(job.progress, 500),
                            utc_now(),
                        )
                        db.commit()
                        return
                    attempt.state = "completed"
                    attempt.summary = _clean_text(result.get("summary", action["action"]), 500)
                    attempt.completed_at = utc_now()
                    if result.get("evidence"):
                        evidence_data = result["evidence"]
                        evidence = BrowserPageEvidence(
                            application_id=job.application_id,
                            session_id=job.session_id,
                            job_id=job.id,
                            origin=evidence_data["origin"],
                            path=evidence_data["path"],
                            title_redacted=evidence_data["title"],
                            snapshot_redacted=evidence_data["snapshot"],
                            screenshot_path=evidence_data["file"],
                            screenshot_sha256=evidence_data["sha256"],
                        )
                        db.add(evidence)
                        db.flush()
                        attempt.evidence_id = evidence.id
                    job.next_action_index = index + 1
                    job.progress = f"Completed structured action {index + 1} of {len(actions)}"
                    job.lease_expires_at = utc_now() + timedelta(seconds=self.LEASE_SECONDS)
                    db.commit()
            except Exception as exc:  # noqa: BLE001 - never return page/Playwright exception details
                with self.factory() as db:
                    job, attempt = (
                        db.get(BrowserJob, job_id),
                        db.get(BrowserActionAttempt, attempt_id),
                    )
                    if not job or job.lease_generation != generation:
                        return
                    uncertain = action["action"] in {
                        "fill_text",
                        "select_option",
                        "upload_artifact",
                    }
                    job.state = "unknown" if uncertain else "failed"
                    job.error_code = (
                        "browser_page_changed"
                        if str(exc) == "unexpected_origin"
                        else "browser_action_failed"
                    )
                    job.progress = (
                        "Browser action stopped; inspect the Console and evidence before retrying"
                    )
                    attempt.state, attempt.summary, attempt.completed_at = (
                        "unknown" if uncertain else "failed",
                        job.progress,
                        utc_now(),
                    )
                    lease = db.get(PlayConsolePackageLease, job.package_name)
                    if lease and lease.owner_kind == "browser" and lease.owner_id == job.id:
                        lease.state = "blocked" if uncertain else "released"
                    db.commit()
                return
        with self.factory() as db:
            job = db.get(BrowserJob, job_id)
            if job and job.lease_generation == generation:
                job.state, job.progress, job.worker_id, job.lease_expires_at = (
                    "completed",
                    "All approved structured actions completed",
                    None,
                    None,
                )
                lease = db.get(PlayConsolePackageLease, job.package_name)
                if lease and lease.owner_kind == "browser" and lease.owner_id == job.id:
                    lease.state = "released"
                db.commit()

    @staticmethod
    def _stop_job(
        db: Session, job: BrowserJob, session: BrowserSession, index: int, state: str, code: str
    ) -> None:
        attempted_mutation = db.scalar(
            select(BrowserActionAttempt.id).where(
                BrowserActionAttempt.job_id == job.id,
                BrowserActionAttempt.state == "completed",
                BrowserActionAttempt.action_type.in_(
                    {"fill_text", "select_option", "upload_artifact"}
                ),
            )
        )
        uncertain = bool(attempted_mutation)
        job.state, job.error_code = ("unknown", code) if uncertain else (state, code)
        job.progress = (
            "External form state may have changed; inspect before retry"
            if uncertain
            else "Stopped before external form changes"
        )
        lease = db.get(PlayConsolePackageLease, job.package_name)
        if lease and lease.owner_kind == "browser" and lease.owner_id == job.id:
            lease.state = "blocked" if uncertain else "released"
        db.commit()

    def _execute_action(self, page, session: BrowserSession, job: BrowserJob, action: dict) -> dict:
        kind = action["action"]
        if kind == "navigate":
            origin, _path = _safe_console_url(action["url"])
            page.goto(
                action["url"],
                wait_until="domcontentloaded",
                timeout=min(settings.console_browser_timeout_seconds, 30) * 1000,
            )
            current = urlsplit(page.url)
            if current.hostname == "accounts.google.com":
                return {
                    "intervention": {
                        "type": "authentication",
                        "message": "Complete Google sign-in manually in the visible browser. Do not share passwords, MFA codes, or recovery codes.",
                    }
                }
            if not _safe_runtime_url(page.url):
                raise RuntimeError("unexpected_origin")
            return {"summary": f"Navigated to approved Play Console origin {origin}"}
        if kind in {"inspect_page", "capture_evidence"}:
            snapshot, file_name, digest = _capture_redacted(page, session, job.id)
            parsed = urlsplit(page.url)
            origin, path = _safe_console_url(
                page.url, allow_auth=parsed.hostname == "accounts.google.com"
            )
            return {
                "summary": "Captured redacted page evidence",
                "evidence": {
                    "origin": origin,
                    "path": path,
                    "title": snapshot["title"],
                    "snapshot": snapshot,
                    "file": file_name,
                    "sha256": digest,
                },
            }
        if kind == "find_field":
            field = page.get_by_label(action["label"], exact=True)
            return {
                "summary": f"Found {field.count()} field(s) with accessible label {action['label']}"
            }
        if kind == "fill_text":
            field = page.get_by_label(action["label"], exact=True)
            if field.count() != 1 or (field.get_attribute("type") or "").casefold() in {
                "password",
                "email",
            }:
                raise RuntimeError("field_not_unique_or_sensitive")
            field.fill(action["value"])
            return {"summary": f"Filled approved field {action['label']}"}
        if kind == "select_option":
            field = page.get_by_label(action["label"], exact=True)
            if field.count() != 1:
                raise RuntimeError("field_not_unique")
            field.select_option(label=action["option"])
            return {"summary": f"Selected approved option for {action['label']}"}
        if kind == "upload_artifact":
            path = _artifact_for_action(self._session_factory, job, action)
            field = page.get_by_label(action["label"], exact=True)
            if field.count() != 1 or (field.get_attribute("type") or "").casefold() != "file":
                raise RuntimeError("upload_field_not_unique")
            field.set_input_files(str(path))
            return {
                "summary": "Uploaded the exact approved release artifact"
                if action.get("artifact_id")
                else "Uploaded the exact approved creative asset"
            }
        if kind == "wait_for_state":
            page.get_by_text(action["expected_text"], exact=True).wait_for(
                state="visible", timeout=action.get("timeout_ms", 10000)
            )
            return {"summary": "Expected page state is visible"}
        if kind == "request_developer_confirmation":
            return {"confirmation": _clean_text(action["message"], 500)}
        if kind == "manual_intervention":
            return {
                "intervention": {
                    "type": "manual_review",
                    "message": _clean_text(action["message"], 500),
                }
            }
        raise RuntimeError("unsupported_action")

    _session_factory: sessionmaker


def _safe_runtime_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    return (
        parsed.scheme == "https"
        and parsed.hostname in {"play.google.com", "accounts.google.com"}
        and parsed.port in (None, 443)
    )


def _artifact_for_action(factory: sessionmaker, job: BrowserJob, action: dict) -> Path:
    with factory() as db:
        if action.get("artifact_id"):
            manifest = db.get(ReleaseManifest, job.manifest_id)
            artifact = db.get(BuildArtifact, action["artifact_id"])
            if not manifest or not artifact or artifact.id != manifest.artifact_id:
                raise RuntimeError("artifact_not_in_manifest")
            build = db.get(BuildJob, artifact.job_id)
            if not build or not belongs_to_build(
                artifact.relative_path, job.application_id, build.id
            ):
                raise RuntimeError("artifact_path_invalid")
            path = verified_path(artifact.relative_path)
            if hashlib.sha256(path.read_bytes()).hexdigest() != manifest.artifact_sha256:
                raise RuntimeError("artifact_changed")
            return path
        manifest = db.get(ReleaseManifest, job.manifest_id)
        asset = db.get(AssetVersion, action.get("asset_id"))
        if (
            not manifest
            or not asset
            or asset.application_id != job.application_id
            or asset.id not in set(manifest.creative_asset_ids or [])
            or asset.sha256 != asset.approved_sha256
        ):
            raise RuntimeError("asset_not_in_manifest")
        from backend.settings import settings as app_settings

        path = (Path(app_settings.creative_asset_dir).resolve() / asset.relative_path).resolve()
        if (
            not path.is_relative_to(Path(app_settings.creative_asset_dir).resolve())
            or not path.is_file()
        ):
            raise RuntimeError("asset_path_invalid")
        if hashlib.sha256(path.read_bytes()).hexdigest() != asset.sha256:
            raise RuntimeError("asset_changed")
        return path


def _get_browser_job(db: Session, application_id: str, job_id: str) -> BrowserJob:
    row = db.get(BrowserJob, job_id)
    if not row or row.application_id != application_id:
        raise HTTPException(status_code=404, detail="Browser job not found")
    return row


def _testing_json(db: Session, application_id: str) -> dict:
    from backend.database.models import PlayTestingStatus

    row = db.scalar(
        select(PlayTestingStatus).where(PlayTestingStatus.application_id == application_id)
    )
    if row:
        account_date = row.account_created_at
        if account_date and account_date.tzinfo is None:
            account_date = account_date.replace(tzinfo=UTC)
        requirement = (
            "closed_test_12_testers_14_days"
            if row.account_type == "personal"
            and account_date
            and account_date > datetime(2023, 11, 13, tzinfo=UTC)
            else "not_subject_to_this_personal_account_rule"
            if row.account_type == "organization"
            or (
                row.account_type == "personal"
                and account_date
                and account_date <= datetime(2023, 11, 13, tzinfo=UTC)
            )
            else "unknown"
        )
        row.account_requirement = requirement
        return {
            "account_type": row.account_type,
            "account_created_at": _iso(account_date),
            "account_requirement": requirement,
            "internal_testing": row.internal_test_status,
            "closed_testing": row.closed_test_status,
            "verified_tester_count": row.verified_tester_count,
            "continuous_opt_in_days": row.continuous_opt_in_days,
            "production_access": row.production_access_status,
            "evidence_note": row.evidence_note,
            "verification_status": "developer_confirmed" if row.verified_at else "unverified",
            "verified_by": row.verified_by,
            "source_url": TESTING_SOURCE,
            "source_checked_at": _iso(row.source_checked_at),
        }
    return {
        "account_type": "unknown",
        "account_requirement": "unknown",
        "internal_testing": "unknown",
        "closed_testing": "unknown",
        "verified_tester_count": None,
        "continuous_opt_in_days": None,
        "production_access": "unknown",
        "verification_status": "unknown",
        "source_url": TESTING_SOURCE,
        "source_checked_at": None,
    }


@router.get("/applications/{application_id}/play-console/readiness")
def get_console_readiness(
    application_id: str, db: Session = Depends(get_db), _: str = Depends(current_user)
) -> dict:
    _app(db, application_id)
    return {
        **browser_readiness(),
        "live_enabled": settings.console_browser_live_enabled,
        "execution_modes": {
            "mock": "simulated, no browser or Google requests",
            "dry_run": "local plan validation only",
            "live": "visible browser, explicit account and expiring action-plan approval",
        },
    }


@router.get("/applications/{application_id}/play-console/profiles")
def list_console_profiles(
    application_id: str, db: Session = Depends(get_db), _: str = Depends(current_user)
) -> list[dict]:
    _app(db, application_id)
    return [
        _profile_json(row)
        for row in db.scalars(
            select(BrowserProfile)
            .where(BrowserProfile.application_id == application_id)
            .order_by(BrowserProfile.created_at.desc())
        )
    ]


@router.post("/applications/{application_id}/play-console/profiles", status_code=201)
def create_console_profile(
    application_id: str,
    payload: ProfileRequest,
    db: Session = Depends(get_db),
    user: str = Depends(current_user),
) -> dict:
    _app(db, application_id)
    if contains_secret_material(payload.name + " " + payload.selected_account_label):
        raise HTTPException(
            status_code=422,
            detail="Profile labels cannot contain credentials or authentication data",
        )
    row = BrowserProfile(
        application_id=application_id,
        name=payload.name.strip(),
        profile_key=str(uuid4()),
        selected_account_label=payload.selected_account_label.strip(),
        created_by=user,
    )
    db.add(row)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=409, detail="A browser profile with this name already exists"
        ) from exc
    db.refresh(row)
    return _profile_json(row)


@router.post("/applications/{application_id}/play-console/profiles/{profile_id}/verify-account")
def verify_console_account(
    application_id: str,
    profile_id: str,
    payload: AccountConfirmation,
    db: Session = Depends(get_db),
    user: str = Depends(current_user),
) -> dict:
    profile = db.get(BrowserProfile, profile_id)
    if not profile or profile.application_id != application_id:
        raise HTTPException(status_code=404, detail="Browser profile not found")
    sessions = list(
        db.scalars(
            select(BrowserSession)
            .where(
                BrowserSession.profile_id == profile.id,
                BrowserSession.state.in_({"active", "manual_auth_required"}),
            )
            .order_by(BrowserSession.created_at.desc())
        )
    )
    session = sessions[0] if sessions else None
    if not payload.confirm_selected_account or not PROFILE_EMAIL_PATTERN.fullmatch(
        payload.account_email.strip()
    ):
        raise HTTPException(
            status_code=422,
            detail="Confirm the account shown in the visible browser using a valid account email",
        )
    if not session or session.state != "active":
        raise HTTPException(
            status_code=409,
            detail="Complete Google authentication manually and verify the Console session first",
        )
    identity = hashlib.sha256(payload.account_email.strip().casefold().encode()).hexdigest()
    profile.account_identity_hash = identity
    session.account_identity_hash = identity
    for intervention in db.scalars(
        select(ManualInterventionRequest).where(
            ManualInterventionRequest.session_id == session.id,
            ManualInterventionRequest.intervention_type == "authentication",
            ManualInterventionRequest.state == "pending",
        )
    ):
        intervention.state, intervention.decision = "resolved", "manual_auth_completed"
        intervention.resolved_at, intervention.resolved_by = utc_now(), user
    db.add(
        SanitizedAuditLog(
            application_id=application_id,
            actor=user,
            action="console_account_identity_confirmed",
            state="developer_confirmed",
            details={"profile_id": profile.id, "identity_hash_prefix": identity[:12]},
        )
    )
    db.commit()
    return {
        "profile_id": profile.id,
        "account_verified": True,
        "identity_hash_prefix": identity[:12],
        "email_persisted": False,
        "session_id": session.id,
    }


@router.get("/applications/{application_id}/play-console/sessions")
def list_console_sessions(
    application_id: str, db: Session = Depends(get_db), _: str = Depends(current_user)
) -> list[dict]:
    _app(db, application_id)
    return [
        _session_json(row)
        for row in db.scalars(
            select(BrowserSession)
            .where(BrowserSession.application_id == application_id)
            .order_by(BrowserSession.created_at.desc())
            .limit(50)
        )
    ]


@router.post("/applications/{application_id}/play-console/sessions", status_code=201)
def create_console_session(
    application_id: str,
    payload: SessionRequest,
    db: Session = Depends(get_db),
    user: str = Depends(current_user),
) -> dict:
    app = _app(db, application_id)
    profile = db.get(BrowserProfile, payload.profile_id)
    if not profile or profile.application_id != application_id:
        raise HTTPException(status_code=404, detail="Browser profile not found")
    if app.package_name and app.package_name != payload.package_name:
        raise HTTPException(
            status_code=409,
            detail="Selected package does not match the Android application workspace",
        )
    if not payload.authorize_visible_browser:
        raise HTTPException(
            status_code=422,
            detail="Explicit authorization is required to open a visible browser session",
        )
    if payload.mode == "live":
        if not settings.console_browser_live_enabled:
            raise HTTPException(
                status_code=403, detail="Live browser mode is disabled by backend configuration"
            )
        readiness = browser_readiness()
        if not readiness["visible_browser_available"]:
            raise HTTPException(
                status_code=409,
                detail="Playwright or its browser binary is unavailable; no installation was attempted",
            )
        active = db.scalar(
            select(BrowserSession.id).where(
                BrowserSession.profile_id == profile.id,
                BrowserSession.state.in_({"queued", "starting", "active", "manual_auth_required"}),
            )
        )
        if active:
            raise HTTPException(
                status_code=409,
                detail="This dedicated profile already has an active browser session",
            )
    row = BrowserSession(
        application_id=application_id,
        profile_id=profile.id,
        package_name=payload.package_name,
        execution_mode=payload.mode,
        account_identity_hash=profile.account_identity_hash,
        state="queued" if payload.mode == "live" else "prepared_local",
        deadline_at=utc_now() + timedelta(seconds=payload.deadline_seconds),
        created_by=user,
    )
    db.add(row)
    db.add(
        SanitizedAuditLog(
            application_id=application_id,
            actor=user,
            action="console_browser_session_prepared",
            state=row.state,
            details={
                "package_name": row.package_name,
                "mode": row.execution_mode,
                "profile_id": profile.id,
            },
        )
    )
    db.commit()
    db.refresh(row)
    return _session_json(row)


@router.get("/applications/{application_id}/play-console/sessions/{session_id}/health")
def console_session_health(
    application_id: str,
    session_id: str,
    request: Request,
    db: Session = Depends(get_db),
    _: str = Depends(current_user),
) -> dict:
    row = db.get(BrowserSession, session_id)
    if not row or row.application_id != application_id:
        raise HTTPException(status_code=404, detail="Browser session not found")
    if row.execution_mode != "live":
        return {**_session_json(row), "external_request_made": False}
    worker = getattr(request.app.state, "console_browser_worker", None)
    handle = worker.runtime.handle(row.id) if worker else None
    if not handle:
        if row.state in {"active", "starting"}:
            row.state, row.last_error_code = "manual_auth_required", "browser_handle_unavailable"
            row.worker_id = None
            row.lease_generation += 1
    else:
        _playwright, _context, page = handle
        parsed = urlsplit(page.url)
        try:
            origin, _path = _safe_console_url(
                page.url, allow_auth=parsed.hostname == "accounts.google.com"
            )
        except HTTPException:
            origin = None
            row.state, row.last_error_code = "failed", "browser_origin_rejected"
        row.current_origin = origin
        if origin == AUTH_ORIGIN:
            row.state = "manual_auth_required"
            row.last_error_code = "manual_google_auth_required"
            pending = db.scalar(
                select(ManualInterventionRequest).where(
                    ManualInterventionRequest.session_id == row.id,
                    ManualInterventionRequest.intervention_type == "authentication",
                    ManualInterventionRequest.state == "pending",
                )
            )
            if not pending:
                db.add(
                    ManualInterventionRequest(
                        application_id=application_id,
                        session_id=row.id,
                        intervention_type="authentication",
                        message="Sign in manually in the visible Google window. Do not share passwords, MFA codes, or recovery codes with PlayPublish AI.",
                    )
                )
        elif origin == PLAY_ORIGIN:
            row.state, row.last_error_code = "active", None
        row.last_health_check_at = utc_now()
    db.commit()
    return {
        **_session_json(row),
        "external_request_made": True,
        "health_status": row.state,
        "browser_handle_available": bool(handle),
    }


@router.post("/applications/{application_id}/play-console/sessions/{session_id}/close")
def close_console_session(
    application_id: str,
    session_id: str,
    db: Session = Depends(get_db),
    user: str = Depends(current_user),
) -> dict:
    row = db.get(BrowserSession, session_id)
    if not row or row.application_id != application_id:
        raise HTTPException(status_code=404, detail="Browser session not found")
    if row.execution_mode == "live" and row.state not in {"closed", "failed"}:
        row.state, row.cancel_requested = "close_requested", True
    else:
        row.state, row.closed_at = "closed", utc_now()
    db.add(
        SanitizedAuditLog(
            application_id=application_id,
            actor=user,
            action="console_browser_session_close_requested",
            state=row.state,
            details={"session_id": row.id, "package_name": row.package_name},
        )
    )
    db.commit()
    return _session_json(row)


@router.post("/applications/{application_id}/play-console/jobs/preview", status_code=201)
def preview_browser_job(
    application_id: str,
    payload: JobPreviewRequest,
    db: Session = Depends(get_db),
    user: str = Depends(current_user),
) -> dict:
    app = _app(db, application_id)
    session = db.get(BrowserSession, payload.session_id)
    if (
        not session
        or session.application_id != application_id
        or session.package_name != app.package_name
        and app.package_name
    ):
        raise HTTPException(
            status_code=409, detail="Browser session does not match this application and package"
        )
    if session.execution_mode != payload.mode:
        raise HTTPException(
            status_code=409, detail="Browser job mode must match the session execution mode"
        )
    if payload.mode == "live" and (
        session.state != "active"
        or not session.account_identity_hash
        or not settings.console_browser_live_enabled
    ):
        raise HTTPException(
            status_code=409,
            detail="Live browser session, verified selected account, and backend live gate are required",
        )
    manifest = _manifest(db, application_id, payload.manifest_id) if payload.manifest_id else None
    if manifest and (
        manifest.package_name != session.package_name or manifest.execution_mode != payload.mode
    ):
        raise HTTPException(
            status_code=409,
            detail="Browser job manifest package or mode does not match the selected session",
        )
    actions = [
        _validate_action_shape(item, index).copy() for index, item in enumerate(payload.actions)
    ]
    if contains_secret_material(_canonical({"metadata": payload.metadata, "actions": actions})):
        raise HTTPException(
            status_code=422, detail="Browser plan contains credential-like material"
        )
    if payload.workflow_type == "compliance" and not payload.compliance_report_id:
        raise HTTPException(
            status_code=422, detail="Compliance assistance requires an approved Phase 6 snapshot"
        )
    _validate_evidence_sources(
        db,
        application_id,
        payload.workflow_type,
        payload.metadata,
        actions,
        manifest,
        payload.compliance_report_id,
    )
    report = (
        db.get(ComplianceReport, payload.compliance_report_id)
        if payload.compliance_report_id
        else None
    )
    if report and report.application_id != application_id:
        raise HTTPException(
            status_code=404, detail="Compliance report not found for this application"
        )
    if payload.workflow_type == "store_listing" and not manifest:
        raise HTTPException(
            status_code=422, detail="Listing assistance requires the approved release manifest"
        )
    fingerprint = _hash(
        {
            "session_id": session.id,
            "package_name": session.package_name,
            "workflow_type": payload.workflow_type,
            "mode": payload.mode,
            "manifest_id": manifest.id if manifest else None,
            "manifest_fingerprint": manifest.fingerprint if manifest else None,
            "compliance_report_id": report.id if report else None,
            "compliance_fingerprint": _current_report_fingerprint(db, report) if report else None,
            "account_identity_hash": session.account_identity_hash,
            "metadata": payload.metadata,
            "actions": actions,
        }
    )
    row = BrowserJob(
        application_id=application_id,
        session_id=session.id,
        profile_id=session.profile_id,
        manifest_id=manifest.id if manifest else None,
        compliance_report_id=report.id if report else None,
        package_name=session.package_name,
        workflow_type=payload.workflow_type,
        execution_mode=payload.mode,
        account_identity_hash=session.account_identity_hash,
        action_plan=actions,
        workflow_metadata=payload.metadata,
        plan_fingerprint=fingerprint,
        state="prepared",
        progress="Prepared for developer review",
        deadline_at=utc_now() + timedelta(seconds=payload.deadline_seconds),
        created_by=user,
    )
    db.add(row)
    db.add(
        SanitizedAuditLog(
            application_id=application_id,
            actor=user,
            action="console_browser_plan_previewed",
            state="prepared",
            fingerprint=fingerprint,
            details={
                "package_name": row.package_name,
                "workflow": row.workflow_type,
                "mode": row.execution_mode,
            },
        )
    )
    db.commit()
    db.refresh(row)
    return {
        **_job_json(row),
        "preview": {
            "metadata": payload.metadata,
            "actions": actions,
            "final_application_creation_automated": False,
            "legal_attestations_automated": False,
            "browser_navigation_performed": False,
            "fingerprint": fingerprint,
        },
    }


@router.post("/applications/{application_id}/play-console/jobs/{job_id}/approve")
def approve_browser_job(
    application_id: str,
    job_id: str,
    payload: BrowserApprovalRequest,
    db: Session = Depends(get_db),
    user: str = Depends(current_user),
) -> dict:
    job = _get_browser_job(db, application_id, job_id)
    session = db.get(BrowserSession, job.session_id)
    if not session or job.state != "prepared" or payload.fingerprint != job.plan_fingerprint:
        raise HTTPException(
            status_code=409, detail="Approval must match the unmodified action-plan preview"
        )
    if not payload.developer_authorized:
        raise HTTPException(status_code=422, detail="Developer authorization is required")
    if job.execution_mode == "live":
        if (
            not settings.console_browser_live_enabled
            or session.state != "active"
            or session.account_identity_hash != job.account_identity_hash
        ):
            raise HTTPException(
                status_code=409,
                detail="Live mode, account identity, or session changed after preview",
            )
        if job.manifest_id:
            manifest = _manifest(db, application_id, job.manifest_id)
            _fresh_manifest(db, manifest, "live")
        if job.compliance_report_id:
            report = db.get(ComplianceReport, job.compliance_report_id)
            approval = db.scalar(
                select(ComplianceApproval).where(
                    ComplianceApproval.report_id == job.compliance_report_id
                )
            )
            if (
                not report
                or not approval
                or approval.evidence_fingerprint != _current_report_fingerprint(db, report)
            ):
                raise HTTPException(
                    status_code=409, detail="Compliance evidence changed after browser-plan preview"
                )
    expires = utc_now() + timedelta(minutes=5)
    row = BrowserApproval(
        job_id=job.id,
        manifest_id=job.manifest_id,
        compliance_report_id=job.compliance_report_id,
        plan_fingerprint=job.plan_fingerprint,
        package_name=job.package_name,
        execution_mode=job.execution_mode,
        account_identity_hash=job.account_identity_hash,
        approved_by=user,
        developer_authorized=True,
        expires_at=expires,
    )
    db.add(row)
    job.approved_by, job.approved_at, job.approval_expires_at = user, utc_now(), expires
    if job.execution_mode == "mock":
        job.state, job.progress = (
            "simulated",
            "Plan simulated locally; no browser or Google request was made",
        )
    elif job.execution_mode == "dry_run":
        job.state, job.progress = (
            "prepared",
            "Plan validated locally; no browser or Google request was made",
        )
    else:
        job.state, job.progress = "queued", "Queued for visible Playwright execution"
    db.add(
        SanitizedAuditLog(
            application_id=application_id,
            actor=user,
            action="console_browser_plan_approved",
            state=job.state,
            fingerprint=job.plan_fingerprint,
            details={
                "job_id": job.id,
                "package_name": job.package_name,
                "mode": job.execution_mode,
                "workflow": job.workflow_type,
                "expires_at": expires.isoformat(),
            },
        )
    )
    db.commit()
    return {
        **_job_json(job),
        "approval_expires_at": _iso(expires),
        "browser_action_performed": False,
    }


@router.get("/applications/{application_id}/play-console/jobs")
def list_browser_jobs(
    application_id: str, db: Session = Depends(get_db), _: str = Depends(current_user)
) -> list[dict]:
    _app(db, application_id)
    return [
        _job_json(row)
        for row in db.scalars(
            select(BrowserJob)
            .where(BrowserJob.application_id == application_id)
            .order_by(BrowserJob.created_at.desc())
            .limit(100)
        )
    ]


@router.get("/applications/{application_id}/play-console/audit")
def list_console_audit(
    application_id: str,
    db: Session = Depends(get_db),
    _: str = Depends(current_user),
) -> list[dict]:
    _app(db, application_id)
    rows = db.scalars(
        select(SanitizedAuditLog)
        .where(
            SanitizedAuditLog.application_id == application_id,
            or_(
                SanitizedAuditLog.action.like("console_%"),
                SanitizedAuditLog.action == "manual_play_reconciliation",
            ),
        )
        .order_by(SanitizedAuditLog.created_at.desc())
        .limit(100)
    )
    return [
        {
            "id": row.id,
            "actor": row.actor,
            "action": row.action,
            "state": row.state,
            "fingerprint": row.fingerprint,
            "details": row.details,
            "created_at": _iso(row.created_at),
        }
        for row in rows
    ]


@router.get("/applications/{application_id}/play-console/jobs/{job_id}")
def get_browser_job(
    application_id: str, job_id: str, db: Session = Depends(get_db), _: str = Depends(current_user)
) -> dict:
    row = _get_browser_job(db, application_id, job_id)
    attempts = list(
        db.scalars(
            select(BrowserActionAttempt)
            .where(BrowserActionAttempt.job_id == row.id)
            .order_by(BrowserActionAttempt.action_index)
        )
    )
    interventions = list(
        db.scalars(
            select(ManualInterventionRequest)
            .where(ManualInterventionRequest.job_id == row.id)
            .order_by(ManualInterventionRequest.requested_at.desc())
        )
    )
    manifest = db.get(ReleaseManifest, row.manifest_id) if row.manifest_id else None
    return {
        **_job_json(row),
        "manifest_fingerprint": manifest.fingerprint if manifest else None,
        "workflow_metadata": row.workflow_metadata,
        "action_plan": row.action_plan,
        "attempts": [
            {
                "id": item.id,
                "action_index": item.action_index,
                "action_type": item.action_type,
                "state": item.state,
                "summary": item.summary,
                "evidence_id": item.evidence_id,
                "started_at": _iso(item.started_at),
                "completed_at": _iso(item.completed_at),
            }
            for item in attempts
        ],
        "interventions": [
            {
                "id": item.id,
                "type": item.intervention_type,
                "message": item.message,
                "state": item.state,
                "decision": item.decision,
                "requested_at": _iso(item.requested_at),
            }
            for item in interventions
        ],
    }


@router.post("/applications/{application_id}/play-console/jobs/{job_id}/cancel")
def cancel_browser_job(
    application_id: str,
    job_id: str,
    db: Session = Depends(get_db),
    user: str = Depends(current_user),
) -> dict:
    job = _get_browser_job(db, application_id, job_id)
    if job.state not in {
        "queued",
        "running",
        "awaiting_confirmation",
        "awaiting_manual_intervention",
    }:
        raise HTTPException(status_code=409, detail="Browser job is not cancellable")
    job.cancel_requested = True
    if job.state != "running":
        mutation_done = db.scalar(
            select(BrowserActionAttempt.id).where(
                BrowserActionAttempt.job_id == job.id,
                BrowserActionAttempt.state == "completed",
                BrowserActionAttempt.action_type.in_(
                    {"fill_text", "select_option", "upload_artifact"}
                ),
            )
        )
        job.state = "unknown" if mutation_done else "cancelled"
        lease = db.get(PlayConsolePackageLease, job.package_name)
        if lease and lease.owner_kind == "browser" and lease.owner_id == job.id:
            lease.state = "blocked" if mutation_done else "released"
    db.add(
        SanitizedAuditLog(
            application_id=application_id,
            actor=user,
            action="console_browser_job_cancel_requested",
            state=job.state,
            fingerprint=job.plan_fingerprint,
            details={"job_id": job.id},
        )
    )
    db.commit()
    return _job_json(job)


@router.post("/applications/{application_id}/play-console/jobs/{job_id}/reconcile")
def reconcile_browser_job(
    application_id: str,
    job_id: str,
    payload: BrowserReconciliationRequest,
    db: Session = Depends(get_db),
    user: str = Depends(current_user),
) -> dict:
    job = _get_browser_job(db, application_id, job_id)
    manifest = _manifest(db, application_id, job.manifest_id) if job.manifest_id else None
    lease = db.get(PlayConsolePackageLease, job.package_name)
    if (
        job.state not in {"unknown", "blocked"}
        or job.execution_mode != "live"
        or job.workflow_type != "store_listing"
        or not manifest
        or manifest.fingerprint != payload.manifest_fingerprint
        or manifest.package_name != payload.package_name
        or job.package_name != manifest.package_name
        or not lease
        or lease.owner_kind != "browser"
        or lease.owner_id != job.id
        or lease.state != "blocked"
    ):
        raise HTTPException(
            status_code=409,
            detail="Only a blocked, uncertain live listing workflow bound to this exact release can be reconciled",
        )
    note = redact_secrets(payload.evidence_note.strip(), limit=2000)
    if not payload.developer_confirmed or len(note) < 20 or contains_secret_material(note):
        raise HTTPException(status_code=422, detail="Explicit developer confirmation and a redacted observation note are required")
    if payload.observed_status != "unresolved" and not payload.confirm_package_lock_release:
        raise HTTPException(status_code=422, detail="Confirm the exact package lock release after reviewing Console state")
    evidence_rows = []
    for evidence_id in payload.evidence_ids:
        evidence = db.get(BrowserPageEvidence, evidence_id)
        evidence_session = db.get(BrowserSession, evidence.session_id) if evidence else None
        if (
            not evidence
            or evidence.application_id != application_id
            or evidence.job_id != job.id
            or not evidence_session
            or evidence_session.package_name != job.package_name
        ):
            raise HTTPException(status_code=422, detail="Evidence must be recorded for this exact browser session")
        evidence_rows.append(evidence)
    if payload.observed_status == "manifest_matches" and not evidence_rows:
        raise HTTPException(status_code=422, detail="A manifest-matching observation must include recorded screenshot evidence")
    record = ReconciliationRecord(
        application_id=application_id,
        manifest_id=manifest.id,
        browser_job_id=job.id,
        package_name=manifest.package_name,
        manifest_fingerprint=manifest.fingerprint,
        observed_status=payload.observed_status,
        evidence_note=note,
        evidence_ids=[item.id for item in evidence_rows],
        developer_confirmed=True,
        lock_released=payload.observed_status != "unresolved",
        confirmed_by=user,
        confirmed_at=utc_now(),
    )
    db.add(record)
    if payload.observed_status == "manifest_matches":
        job.state, job.error_code = "completed", None
        job.progress = "Developer confirmed the listing matches the approved manifest using recorded Console evidence"
        lease.state = "released"
    elif payload.observed_status == "no_change_confirmed":
        job.state, job.error_code = "failed", "manual_reconciliation_confirmed_no_change"
        job.progress = "Developer confirmed no listing change remains; prepare a fresh approved plan before retry"
        lease.state = "released"
    else:
        job.state, job.error_code = "unknown", "manual_reconciliation_unresolved"
        job.progress = "Review did not establish the external outcome; the package remains blocked"
    db.add(
        SanitizedAuditLog(
            application_id=application_id,
            actor=user,
            action="console_browser_manual_reconciliation",
            state=payload.observed_status,
            fingerprint=manifest.fingerprint,
            details={"job_id": job.id, "package_name": job.package_name,
                     "evidence_ids": [item.id for item in evidence_rows],
                     "package_lock_released": record.lock_released},
        )
    )
    db.commit()
    return {"id": record.id, "job_id": job.id, "manifest_fingerprint": manifest.fingerprint,
        "observed_status": record.observed_status, "lock_released": record.lock_released,
        "state": job.state, "confirmed_by": user, "confirmed_at": _iso(record.confirmed_at)}


@router.post(
    "/applications/{application_id}/play-console/jobs/{job_id}/interventions/{intervention_id}/resolve"
)
def resolve_browser_intervention(
    application_id: str,
    job_id: str,
    intervention_id: str,
    payload: InterventionResolution,
    db: Session = Depends(get_db),
    user: str = Depends(current_user),
) -> dict:
    job = _get_browser_job(db, application_id, job_id)
    intervention = db.get(ManualInterventionRequest, intervention_id)
    if (
        not intervention
        or intervention.job_id != job.id
        or intervention.application_id != application_id
        or intervention.state != "pending"
    ):
        raise HTTPException(status_code=404, detail="Pending intervention not found")
    if not payload.developer_confirmed:
        raise HTTPException(status_code=422, detail="Developer confirmation is required")
    session = db.get(BrowserSession, job.session_id)
    if payload.decision == "continue":
        if intervention.intervention_type == "authentication" and (
            not session or session.state != "active" or not session.account_identity_hash
        ):
            raise HTTPException(
                status_code=409,
                detail="Authenticate manually and verify the selected account before continuing",
            )
        job.state, job.progress = (
            "queued",
            "Developer resolved the intervention; continuing with the next approved action",
        )
        job.next_action_index += 1
    elif payload.decision == "manual_action_completed":
        if intervention.intervention_type != "developer_confirmation":
            raise HTTPException(
                status_code=422,
                detail="Manual action completion applies only to an explicit developer-confirmation checkpoint",
            )
        job.state, job.progress = (
            "queued",
            "Developer confirmed the manual step; continuing with the next approved action",
        )
        job.next_action_index += 1
    else:
        job.cancel_requested = True
        mutation_done = db.scalar(
            select(BrowserActionAttempt.id).where(
                BrowserActionAttempt.job_id == job.id,
                BrowserActionAttempt.state == "completed",
                BrowserActionAttempt.action_type.in_(
                    {"fill_text", "select_option", "upload_artifact"}
                ),
            )
        )
        job.state = "unknown" if mutation_done else "cancelled"
        lease = db.get(PlayConsolePackageLease, job.package_name)
        if lease and lease.owner_kind == "browser" and lease.owner_id == job.id:
            lease.state = "blocked" if mutation_done else "released"
    intervention.state, intervention.decision = "resolved", payload.decision
    intervention.resolved_at, intervention.resolved_by = utc_now(), user
    db.add(
        SanitizedAuditLog(
            application_id=application_id,
            actor=user,
            action="console_manual_intervention_resolved",
            state=payload.decision,
            fingerprint=job.plan_fingerprint,
            details={"job_id": job.id, "intervention_id": intervention.id},
        )
    )
    db.commit()
    return _job_json(job)


@router.get("/applications/{application_id}/play-console/evidence/{evidence_id}")
def get_console_evidence(
    application_id: str,
    evidence_id: str,
    db: Session = Depends(get_db),
    _: str = Depends(current_user),
) -> dict:
    row = db.get(BrowserPageEvidence, evidence_id)
    if not row or row.application_id != application_id:
        raise HTTPException(status_code=404, detail="Browser evidence not found")
    return {
        "id": row.id,
        "origin": row.origin,
        "path": row.path,
        "title": row.title_redacted,
        "snapshot": row.snapshot_redacted,
        "screenshot_sha256": row.screenshot_sha256,
        "screenshot_url": f"/applications/{application_id}/play-console/evidence/{evidence_id}/screenshot",
        "created_at": _iso(row.created_at),
    }


@router.get("/applications/{application_id}/play-console/evidence/{evidence_id}/screenshot")
def download_console_evidence(
    application_id: str,
    evidence_id: str,
    db: Session = Depends(get_db),
    _: str = Depends(current_user),
):
    row = db.get(BrowserPageEvidence, evidence_id)
    if not row or row.application_id != application_id or not row.screenshot_path:
        raise HTTPException(status_code=404, detail="Browser screenshot not found")
    root = Path(settings.console_browser_evidence_dir).resolve()
    path = (root / row.screenshot_path).resolve()
    if (
        not path.is_relative_to(root)
        or not path.is_file()
        or hashlib.sha256(path.read_bytes()).hexdigest() != row.screenshot_sha256
    ):
        raise HTTPException(
            status_code=404,
            detail="Redacted evidence artifact is missing or failed integrity verification",
        )
    return FileResponse(
        path, media_type="image/png", filename=f"play-console-evidence-{row.id}.png"
    )


@router.get("/applications/{application_id}/play-console/testing-requirements")
def get_play_testing_requirements(
    application_id: str, db: Session = Depends(get_db), _: str = Depends(current_user)
) -> dict:
    _app(db, application_id)
    status = _testing_json(db, application_id)
    db.commit()
    return {
        **status,
        "policy": {
            "personal_accounts_created_after": "2023-11-13",
            "closed_testing_minimum_testers": 12,
            "continuous_opt_in_days": 14,
            "internal_testing_is_optional": True,
            "applies_to_all_accounts": False,
            "note": "Specific production access requirements depend on the developer account. Unknown account type/date leaves applicability unknown.",
        },
    }


@router.put("/applications/{application_id}/play-console/testing-requirements")
def update_play_testing_requirements(
    application_id: str,
    payload: TestingStatusRequest,
    db: Session = Depends(get_db),
    user: str = Depends(current_user),
) -> dict:
    _app(db, application_id)
    note = (
        redact_secrets(payload.evidence_note.strip(), limit=2000) if payload.evidence_note else None
    )
    if payload.developer_confirmed and (
        not note or len(note) < 20 or contains_secret_material(note)
    ):
        raise HTTPException(
            status_code=422,
            detail="Provide a redacted observation note when confirming test status",
        )
    from backend.database.models import PlayTestingStatus

    row = db.scalar(
        select(PlayTestingStatus).where(PlayTestingStatus.application_id == application_id)
    )
    if not row:
        row = PlayTestingStatus(application_id=application_id, official_source_url=TESTING_SOURCE)
        db.add(row)
    row.account_type = payload.account_type
    row.account_created_at = payload.account_created_at
    row.internal_test_status = payload.internal_test_status
    row.closed_test_status = payload.closed_test_status
    row.verified_tester_count = payload.verified_tester_count
    row.continuous_opt_in_days = payload.continuous_opt_in_days
    row.production_access_status = payload.production_access_status
    row.evidence_note = note
    row.official_source_url, row.source_checked_at = TESTING_SOURCE, utc_now()
    row.verified_by, row.verified_at = (
        (user, utc_now()) if payload.developer_confirmed else (None, None)
    )
    db.commit()
    return _testing_json(db, application_id)
