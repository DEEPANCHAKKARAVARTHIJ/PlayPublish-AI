"""Approval-bound, visible Play Console browser assistance.

All browser actions are schema-validated and use semantic locators. Page text is
untrusted evidence; the agent never executes page or model-provided JavaScript.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import logging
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
    ReconciliationRecord,
    ReleaseManifest,
    SanitizedAuditLog,
    StoreListingApproval,
    StoreListingVersion,
    utc_now,
)
from backend.package_identity import application_package, require_package
from backend.package_leases import (
    MUTATING_BROWSER_ACTIONS,
    acquire_package_lease,
    browser_job_has_uncertain_mutation,
    current_lease,
    release_blocked_lease_after_reconciliation,
    set_owned_lease_state,
)
from backend.publishing import (
    _fresh_manifest,
    _iso,
    _manifest,
)
from backend.security.secrets import contains_secret_material, redact_secrets
from backend.settings import settings

logger = logging.getLogger(__name__)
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
# Paths that can expose credentials, MFA challenges or OAuth state; never captured.
SENSITIVE_PATH = re.compile(
    r"signin|signup|challenge|recovery|password|oauth|servicelogin|accountchooser|"
    r"\b2fa\b|totp|consent|/v3/signin|speedbump",
    re.IGNORECASE,
)
DEVELOPER_PATH = re.compile(r"/developers/(\d{1,30})(?:/|$)")
APP_PATH = re.compile(r"/app/(\d{1,30})(?:/|$)")
IDENTITY_DEVELOPER = "developer_confirmed"
IDENTITY_VERIFIED = "independently_verified"
IDENTITY_MISMATCH = "observed_mismatch"
# Top-level navigation stays on these origins. Subresources may additionally load from
# Google static/user-content hosts that Play Console and Google sign-in depend on.
NAVIGATION_HOSTS = frozenset({"play.google.com", "accounts.google.com"})


class BrowserGateError(RuntimeError):
    """A per-action safety recheck failed; the code is persisted, never page text."""


class EvidenceWithheld(RuntimeError):
    """Evidence capture refused or could not be redacted safely (fail closed)."""


def _identity_status(identity_hash: str | None, source: str | None) -> str:
    if not identity_hash:
        return "unverified"
    if source == IDENTITY_MISMATCH:
        return IDENTITY_MISMATCH
    return IDENTITY_VERIFIED if source == IDENTITY_VERIFIED else IDENTITY_DEVELOPER


def _email_hash(email: str) -> str:
    return hashlib.sha256(email.strip().casefold().encode()).hexdigest()


def _allowed_resource_host(host: str) -> bool:
    host = host.casefold().rstrip(".")
    if host in NAVIGATION_HOSTS or host in settings.console_browser_resource_hosts:
        return True
    return any(
        host.endswith(suffix) and host != suffix.lstrip(".")
        for suffix in settings.console_browser_resource_host_suffixes
    )


def route_decision(url: str, *, navigation: bool, main_frame: bool) -> str:
    """Return "allow" or a short block reason. Pure function so it is unit-testable.

    The agent never modifies headers, injects scripts, masks automation, or solves
    challenges; Google's own sign-in and abuse protections load unmodified.
    """
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        return "invalid_url"
    if parsed.scheme in {"data", "blob", "about"}:
        return "allow"
    if parsed.scheme != "https" or port not in (None, 443) or parsed.username or parsed.password:
        return "insecure_or_credentialed_url"
    host = (parsed.hostname or "").casefold()
    if navigation and main_frame:
        if host == "play.google.com" and (
            parsed.path == "/console" or parsed.path.startswith("/console/")
        ):
            return "allow"
        if host == "accounts.google.com":
            return "allow"
        return "top_level_navigation_blocked"
    return "allow" if _allowed_resource_host(host) else "resource_host_not_allowlisted"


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
    # The Play Console developer account and app the developer approves this plan for.
    # Live plans that change anything must name them; every mutation is checked against them.
    console_developer_id: str | None = Field(default=None, pattern=r"^[0-9]{5,25}$")
    console_app_id: str | None = Field(default=None, pattern=r"^[0-9]{5,25}$")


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
    # Manifest-bound workflows must cite the manifest fingerprint; other workflows
    # (application registration, compliance) cite the approved plan fingerprint.
    manifest_fingerprint: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    plan_fingerprint: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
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
        "account_identity_status": _identity_status(
            row.account_identity_hash, row.account_identity_source
        ),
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
        "account_identity_status": _identity_status(
            row.account_identity_hash, row.account_identity_source
        ),
        "account_independently_verified": row.account_identity_source == IDENTITY_VERIFIED,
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
        "authorization_sequence": row.authorization_sequence,
        "console_identity": row.console_identity,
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
        # Exactly one of artifact_id (the manifest AAB) or asset_id (a manifest image).
        "upload_artifact": (
            {"action", "label", "artifact_id"} if "artifact_id" in data else {"action", "label", "asset_id"}
        ),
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
            if action["action"] == "select_option" and action["option"].casefold() not in {
                str(value).casefold() for value in fields.values()
            }:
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
            if action["action"] == "upload_artifact" and (
                action.get("artifact_id") != manifest.artifact_id
                if "artifact_id" in action
                else action.get("asset_id") not in set(manifest.creative_asset_ids or [])
            ):
                raise HTTPException(
                    status_code=409,
                    detail="Uploaded artifact or creative asset is not included in the release manifest",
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


def secure_profile_directory(profile_key: str) -> Path:
    """Create the profile directory with owner-only access (POSIX 0700, Windows ACL limited
    to the service account and SYSTEM). A profile holds a live Google session, so the browser
    is never opened when the restriction cannot be applied."""
    from backend.builds.signing import secure_signing_path

    root = Path(settings.console_browser_profile_dir).resolve()
    directory = (root / profile_key).resolve()
    if not directory.is_relative_to(root) or directory == root:
        raise RuntimeError("profile_path_invalid")
    root.mkdir(parents=True, exist_ok=True)
    directory.mkdir(parents=True, exist_ok=True)
    try:
        secure_signing_path(root, directory=True)
        secure_signing_path(directory, directory=True)
    except RuntimeError as exc:
        raise RuntimeError("profile_permissions_unenforceable") from exc
    return directory


class PlaywrightRuntime:
    """Visible persistent profile owner. The profile directory may contain auth state and is never exported."""

    headless = False

    def __init__(self):
        self._lock = threading.RLock()
        self._handles: dict[str, tuple[object, object, object]] = {}
        self.blocked_requests: dict[str, int] = {}

    def _launch(self, playwright, directory: Path):
        return playwright.chromium.launch_persistent_context(
            user_data_dir=str(directory),
            headless=self.headless,
            accept_downloads=False,
            timeout=settings.console_browser_timeout_seconds * 1000,
        )

    def open(self, session: BrowserSession, profile: BrowserProfile) -> tuple[str, str]:
        if not browser_readiness()["visible_browser_available"]:
            raise RuntimeError("browser_unavailable")
        from playwright.sync_api import sync_playwright

        directory = secure_profile_directory(profile.profile_key)
        playwright = sync_playwright().start()
        context = None
        try:
            context = self._launch(playwright, directory)
            context.route("**/*", self._route_request)
            context.on("page", self._guard_new_page)
            page = context.pages[0] if context.pages else context.new_page()
            page.set_default_timeout(min(settings.console_browser_timeout_seconds, 30) * 1000)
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
    def _guard_new_page(page) -> None:
        # Pop-ups inherit the context route; any non-approved top-level page is closed.
        try:
            if page.url not in {"", "about:blank"} and not _safe_runtime_url(page.url):
                page.close()
        except Exception:  # noqa: BLE001, S110 - closing an unapproved pop-up is best effort
            pass

    def _route_request(self, route) -> None:
        request = route.request
        try:
            navigation = request.is_navigation_request()
            main_frame = navigation and request.frame == request.frame.page.main_frame
        except Exception:  # noqa: BLE001 - unknown frames are treated as top-level navigation
            navigation, main_frame = True, True
        decision = route_decision(request.url, navigation=navigation, main_frame=main_frame)
        if decision != "allow":
            host = (urlsplit(request.url).hostname or "invalid")[:120]
            with self._lock:
                key = f"{decision}:{host}"
                self.blocked_requests[key] = self.blocked_requests.get(key, 0) + 1
            route.abort("blockedbyclient")
            return
        self._continue(route)

    def _continue(self, route) -> None:
        """Forward an approved request unchanged (no header, cookie or script injection)."""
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
            try:
                self.close(session_id)
            except Exception:  # noqa: BLE001 - close every remaining session regardless
                logger.warning("Browser session %s did not close cleanly", session_id[:8])


MASK_SELECTORS = (
    "input",
    "textarea",
    "select",
    '[contenteditable="true"]',
    "[data-sensitive='true']",
    "[aria-label*='Google Account']",
    "img[src*='googleusercontent']",
)
MAX_MASK_BOXES = 300


def sensitive_page_reason(url: str) -> str | None:
    """Return why a page must never be captured, or None when capture may proceed."""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return "invalid_url"
    host = (parsed.hostname or "").casefold()
    if host != "play.google.com":
        return "authentication_or_non_console_page"
    if not (parsed.path == "/console" or parsed.path.startswith("/console/")):
        return "non_console_path"
    if SENSITIVE_PATH.search(parsed.path):
        return "sensitive_path"
    return None


def _mask_boxes(page) -> list[tuple[int, int, int, int]]:
    """Collect every region to mask. Any locator failure raises so capture fails closed."""
    boxes: list[tuple[int, int, int, int]] = []
    locators = [page.locator(selector) for selector in MASK_SELECTORS]
    locators.append(page.get_by_text(EMAIL_PATTERN))
    for locator in locators:
        items = locator.all()
        if len(items) + len(boxes) > MAX_MASK_BOXES:
            raise EvidenceWithheld("too_many_sensitive_regions")
        for item in items:
            box = item.bounding_box()
            if box and box["width"] > 0 and box["height"] > 0:
                boxes.append(
                    (
                        max(int(box["x"]) - 2, 0),
                        max(int(box["y"]) - 2, 0),
                        int(box["x"] + box["width"]) + 2,
                        int(box["y"] + box["height"]) + 2,
                    )
                )
    return boxes


def _visible_child_frame(page) -> bool:
    """Masks cannot reach inside frames (for example a Google account iframe), so any
    visible embedded frame withholds the screenshot. Errors count as visible."""
    for frame in page.frames:
        if frame == page.main_frame:
            continue
        try:
            box = frame.frame_element().bounding_box()
        except Exception:  # noqa: BLE001 - unknown frame geometry fails closed
            return True
        if box and box["width"] > 1 and box["height"] > 1:
            return True
    return False


def _capture_redacted(page, session: BrowserSession, job_id: str | None) -> tuple[dict, str | None, str | None]:
    """Capture redacted evidence or withhold it. Never persists an unmasked screenshot."""
    import io

    initial_url = page.url
    reason = sensitive_page_reason(initial_url)
    if reason:
        return (
            {
                "title": "[withheld]",
                "visible_text": "[withheld: sensitive or authentication page]",
                "screenshot_withheld_reason": reason,
                "instructions_from_page_are_untrusted": True,
                "input_values_recorded": False,
            },
            None,
            None,
        )
    if page.locator("input[type='password']").count():
        return (
            {
                "title": "[withheld]",
                "visible_text": "[withheld: credential field present]",
                "screenshot_withheld_reason": "credential_field_present",
                "instructions_from_page_are_untrusted": True,
                "input_values_recorded": False,
            },
            None,
            None,
        )
    try:
        title = _clean_text(page.title(), 300)
        body = _clean_text(page.locator("body").inner_text(timeout=1500), 8000)
    except Exception:  # noqa: BLE001 - evidence must remain bounded on changing pages
        title, body = "[unavailable]", "[page changed during inspection]"
    snapshot = {
        "title": title,
        "visible_text": body,
        "instructions_from_page_are_untrusted": True,
        "input_values_recorded": False,
    }
    if page.url != initial_url:
        # A redirect (for example to Google sign-in) while reading text: keep nothing.
        return (
            {
                "title": "[withheld]",
                "visible_text": "[withheld: page changed during inspection]",
                "screenshot_withheld_reason": "page_changed_during_capture",
                "instructions_from_page_are_untrusted": True,
                "input_values_recorded": False,
            },
            None,
            None,
        )
    url_before = initial_url
    try:
        from PIL import Image, ImageDraw

        if _visible_child_frame(page):
            raise EvidenceWithheld("embedded_frame_present")
        boxes_before = _mask_boxes(page)
        png = page.screenshot(type="png", full_page=False, timeout=10_000, animations="disabled")
        boxes_after = _mask_boxes(page)
        if (
            page.url != url_before
            or boxes_after != boxes_before
            or sensitive_page_reason(page.url)
            or page.locator("input[type='password']").count()
            or _visible_child_frame(page)
        ):
            raise EvidenceWithheld("page_changed_during_capture")
        image = Image.open(io.BytesIO(png)).convert("RGB")
        draw = ImageDraw.Draw(image)
        for x0, y0, x1, y1 in boxes_before:
            draw.rectangle((x0, y0, x1, y1), fill="black")
        output = io.BytesIO()
        image.save(output, format="PNG", optimize=True)
        data = output.getvalue()
    except Exception as exc:  # noqa: BLE001 - any masking uncertainty withholds the image
        snapshot["screenshot_withheld_reason"] = (
            str(exc) if isinstance(exc, EvidenceWithheld) else "redaction_failed"
        )
        return snapshot, None, None
    root = Path(settings.console_browser_evidence_dir).resolve()
    root.mkdir(parents=True, exist_ok=True)
    file_name = f"{uuid4()}.png"
    path = root / file_name
    with path.open("xb") as handle:
        handle.write(data)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    snapshot["masked_regions"] = len(boxes_before)
    return snapshot, file_name, hashlib.sha256(data).hexdigest()


def _observe_account_email(page) -> str | None:
    """Read the signed-in account from Google's account control; never from typed input."""
    try:
        controls = page.locator("[aria-label*='Google Account']").all()[:5]
        for control in controls:
            label = control.get_attribute("aria-label") or ""
            match = EMAIL_PATTERN.search(label)
            if match:
                return match.group(0)
    except Exception:  # noqa: BLE001 - absence of an observable identity is handled by callers
        return None
    return None


def verify_console_identity(page, job: BrowserJob, session: BrowserSession) -> dict:
    """Verify the live page belongs to the approved account, developer and package.

    Raises BrowserGateError on any mismatch or when identity cannot be observed.
    Returns the identity observed, which callers pin on the job.
    """
    if not _safe_runtime_url(page.url):
        raise BrowserGateError("unexpected_origin")
    parsed = urlsplit(page.url)
    if parsed.hostname != "play.google.com" or not parsed.path.startswith("/console"):
        raise BrowserGateError("mutation_outside_console")
    email = _observe_account_email(page)
    if not email:
        raise BrowserGateError("account_identity_unobservable")
    if not job.account_identity_hash or _email_hash(email) != job.account_identity_hash:
        raise BrowserGateError("account_identity_mismatch")
    developer = DEVELOPER_PATH.search(parsed.path)
    app_match = APP_PATH.search(parsed.path)
    observed = {
        "developer_id": developer.group(1) if developer else None,
        "app_id": app_match.group(1) if app_match else None,
        "package_name": None,
    }
    if not observed["developer_id"]:
        raise BrowserGateError("developer_identity_unobservable")
    if job.workflow_type == "application_registration":
        if observed["app_id"]:
            raise BrowserGateError("registration_page_bound_to_existing_app")
    else:
        if not observed["app_id"]:
            raise BrowserGateError("application_identity_unobservable")
        package_marker = page.get_by_text(job.package_name, exact=True)
        if package_marker.count() < 1:
            raise BrowserGateError("package_identity_mismatch")
        observed["package_name"] = job.package_name
    pinned = job.console_identity or {}
    if job.execution_mode == "live" and not pinned.get("developer_id"):
        # Live mutations are only ever checked against the identity in the approved plan.
        raise BrowserGateError("console_identity_not_approved")
    for key in ("developer_id", "app_id"):
        if pinned.get(key) and observed[key] != pinned[key]:
            raise BrowserGateError("console_identity_changed")
    if (
        job.execution_mode == "live"
        and job.workflow_type != "application_registration"
        and observed["app_id"] != pinned.get("app_id")
    ):
        raise BrowserGateError("console_identity_changed")
    return {**observed, "source": pinned.get("source", "first_observation")}


PAUSED_JOB_STATES = ("awaiting_confirmation", "awaiting_manual_intervention", "awaiting_reapproval")


def _aware(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


def apply_observed_identity(db: Session, session: BrowserSession) -> None:
    """Upgrade or downgrade identity strength from an in-browser observation."""
    profile = db.get(BrowserProfile, session.profile_id)
    if not session.account_identity_hash:
        return
    if session.observed_account_hash == session.account_identity_hash:
        session.account_identity_source = IDENTITY_VERIFIED
        if profile and profile.account_identity_hash == session.account_identity_hash:
            profile.account_identity_source = IDENTITY_VERIFIED
    elif session.observed_account_hash:
        # The visible browser is signed in to a different account than the developer confirmed.
        session.account_identity_source = IDENTITY_MISMATCH
        session.last_error_code = "account_identity_mismatch"
    elif session.account_identity_source == IDENTITY_VERIFIED:
        session.account_identity_source = IDENTITY_DEVELOPER


def preflight_browser_action(
    db: Session, job: BrowserJob, session: BrowserSession, *, action: dict | None = None
) -> None:
    """Recheck every live gate immediately before an action. Raises BrowserGateError."""
    now = utc_now()
    if not settings.console_browser_live_enabled:
        raise BrowserGateError("browser_live_mode_disabled")
    if job.execution_mode != "live" or session.execution_mode != "live":
        raise BrowserGateError("browser_mode_mismatch")
    if session.state != "active" or session.cancel_requested:
        raise BrowserGateError("browser_session_not_active")
    if _aware(session.deadline_at) <= now:
        raise BrowserGateError("browser_session_deadline_exceeded")
    if _aware(job.deadline_at) <= now:
        raise BrowserGateError("browser_deadline_exceeded")
    if not job.account_identity_hash or session.account_identity_hash != job.account_identity_hash:
        raise BrowserGateError("browser_account_changed")
    if session.account_identity_source == IDENTITY_MISMATCH:
        raise BrowserGateError("account_identity_mismatch")
    approval = db.scalar(
        select(BrowserApproval).where(
            BrowserApproval.job_id == job.id,
            BrowserApproval.plan_fingerprint == job.plan_fingerprint,
        )
    )
    if (
        not approval
        or not approval.developer_authorized
        or _aware(approval.expires_at) <= now
        or approval.authorized_sequence != job.authorization_sequence
        or approval.account_identity_hash != job.account_identity_hash
        or approval.execution_mode != job.execution_mode
        or approval.package_name != job.package_name
    ):
        raise BrowserGateError("browser_approval_expired")
    if job.manifest_id:
        manifest = db.get(ReleaseManifest, job.manifest_id)
        if not manifest:
            raise BrowserGateError("release_manifest_missing")
        try:
            _fresh_manifest(db, manifest, "live")
        except HTTPException as exc:
            raise BrowserGateError("release_manifest_stale") from exc
    if job.compliance_report_id:
        report = db.get(ComplianceReport, job.compliance_report_id)
        compliance_approval = db.scalar(
            select(ComplianceApproval).where(
                ComplianceApproval.report_id == job.compliance_report_id
            )
        )
        if (
            not report
            or not compliance_approval
            or compliance_approval.evidence_fingerprint != _current_report_fingerprint(db, report)
        ):
            raise BrowserGateError("compliance_approval_stale")
    if any(item["action"] in MUTATING_BROWSER_ACTIONS for item in job.action_plan):
        lease = current_lease(db, job.package_name)
        if (
            not lease
            or lease.owner_kind != "browser"
            or lease.owner_id != job.id
            or lease.state != "held"
        ):
            raise BrowserGateError("package_lease_not_held")
    if action and action["action"] == "navigate":
        try:
            _safe_console_url(action["url"])
        except HTTPException as exc:
            raise BrowserGateError("navigation_not_allowed") from exc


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
                # A restarted browser must have its account observed again.
                if session.account_identity_source == IDENTITY_VERIFIED:
                    session.account_identity_source = IDENTITY_DEVELOPER
            for job in db.scalars(select(BrowserJob).where(BrowserJob.state == "running")):
                self._mark_job_unknown(
                    db, job, "browser_restart_outcome_unknown",
                    "Browser stopped during execution; review Console before continuing",
                )
            db.commit()
        self._thread = threading.Thread(
            target=self._run, name="console-browser-worker", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=30)
            if self._thread.is_alive():
                logger.warning("Browser worker is still finishing; it closes its sessions on exit")
                return
        try:
            self.runtime.stop_all()
        except Exception:  # noqa: BLE001 - shutdown must continue for the other workers
            logger.warning("Browser sessions could not all be closed at shutdown")

    def process_once(self) -> bool:
        return (
            self._recover_stale_jobs()
            or self._close_requested_session()
            or self._expire_sessions()
            or self._start_queued_session()
            or self._process_queued_job()
            or self._observe_sessions()
        )

    @staticmethod
    def _mark_job_unknown(db: Session, job: BrowserJob, code: str, progress: str) -> None:
        """Running-state recovery: outcome unknown, lease blocked if any mutation may have run."""
        now = utc_now()
        for attempt in db.scalars(
            select(BrowserActionAttempt).where(
                BrowserActionAttempt.job_id == job.id,
                BrowserActionAttempt.state == "running",
            )
        ):
            attempt.state, attempt.summary, attempt.completed_at = (
                "unknown",
                "Outcome requires manual review",
                now,
            )
        db.flush()
        uncertain = browser_job_has_uncertain_mutation(db, job.id)
        job.state = "unknown" if uncertain else "failed"
        job.error_code, job.progress = code, progress
        job.worker_id, job.lease_expires_at = None, None
        job.lease_generation += 1
        set_owned_lease_state(
            db, job.package_name, "browser", job.id, "blocked" if uncertain else "released"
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
            paused = list(
                db.scalars(
                    select(BrowserJob).where(
                        BrowserJob.state.in_(PAUSED_JOB_STATES),
                        BrowserJob.deadline_at < now,
                    )
                )
            )
            if not jobs and not paused:
                return False
            for job in jobs:
                self._mark_job_unknown(
                    db, job, "browser_worker_lease_expired",
                    "Browser worker lease expired; inspect Play Console before retrying",
                )
            for job in paused:
                self._finish_gate_failure(db, job, "browser_deadline_exceeded")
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
        try:
            self.runtime.close(session_id)
        finally:
            with self.factory() as db:
                row = db.get(BrowserSession, session_id)
                if row and row.state == "close_requested":
                    row.state, row.closed_at, row.worker_id = "closed", utc_now(), None
                    db.commit()
        return True

    def _observe_sessions(self) -> bool:
        """Independently observe the signed-in account in the worker thread (Playwright affinity)."""
        now = utc_now()
        changed = False
        with self.factory() as db:
            rows = list(
                db.scalars(
                    select(BrowserSession).where(
                        BrowserSession.execution_mode == "live",
                        BrowserSession.state == "active",
                    )
                )
            )
            for row in rows:
                last = row.observed_account_at
                if last and last.tzinfo is None:
                    last = last.replace(tzinfo=UTC)
                if last and now - last < timedelta(seconds=10):
                    continue
                handle = self.runtime.handle(row.id)
                if not handle:
                    continue
                page = handle[2]
                if urlsplit(page.url).hostname != "play.google.com":
                    continue
                email = _observe_account_email(page)
                row.observed_account_at = now
                row.observed_account_hash = _email_hash(email) if email else None
                apply_observed_identity(db, row)
                changed = True
            if changed:
                db.commit()
        return False

    def _run(self) -> None:
        try:
            while not self._stop.is_set():
                try:
                    if not self.process_once():
                        self._stop.wait(0.5)
                except Exception:  # noqa: BLE001 - keep worker alive while persisting no upstream detail
                    self._stop.wait(1)
        finally:
            # Playwright sync objects belong to this thread: close every session here.
            try:
                self.runtime.stop_all()
            except Exception:  # noqa: BLE001
                logger.warning("Browser sessions could not all be closed on worker exit")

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
        opened = False
        try:
            with self.factory() as db:
                session, profile = (
                    db.get(BrowserSession, session_id),
                    db.get(BrowserProfile, profile_id),
                )
                if not session or not profile:
                    return True
                browser_version, current_url = self.runtime.open(session, profile)
                opened = True
                current_origin, _path = _safe_console_url(current_url, allow_auth=True)
                session = db.get(BrowserSession, session_id)
                if not session or session.lease_generation != generation:
                    # Superseded while opening: never leave an orphaned signed-in window.
                    self.runtime.close(session_id)
                    return True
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
            if opened:
                try:
                    self.runtime.close(session_id)
                except Exception:  # noqa: BLE001, S110 - failure is persisted below
                    pass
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
                .where(
                    BrowserJob.id == job.id,
                    BrowserJob.state == "queued",
                    BrowserJob.lease_generation == job.lease_generation,
                )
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
            db.expire_all()
            job, session = db.get(BrowserJob, job_id), db.get(BrowserSession, row.session_id)
            if not job or not session or not self.runtime.handle(session.id):
                if job:
                    self._finish_gate_failure(db, job, "browser_session_not_active")
                    db.commit()
                return True
            mutating = any(
                action["action"] in MUTATING_BROWSER_ACTIONS for action in job.action_plan
            )
            if mutating and not self._acquire_package_lease(db, job):
                self._finish_gate_failure(db, job, "package_operation_conflict")
                db.commit()
                return True
            try:
                preflight_browser_action(db, job, session)
            except BrowserGateError as exc:
                self._finish_gate_failure(db, job, str(exc))
                db.commit()
                return True
            db.commit()
        self._execute_plan(job_id, generation)
        return True

    @staticmethod
    def _finish_gate_failure(db: Session, job: BrowserJob, code: str) -> None:
        """Stop before the next action. Keep the lease blocked if any mutation may have run."""
        uncertain = browser_job_has_uncertain_mutation(db, job.id)
        job.state = "unknown" if uncertain else "failed"
        job.error_code = code
        job.progress = (
            "A safety recheck failed after Console form changes; reconcile before retrying"
            if uncertain
            else "A safety recheck failed before any Console change; prepare a fresh approved plan"
        )
        job.worker_id, job.lease_expires_at = None, None
        set_owned_lease_state(
            db, job.package_name, "browser", job.id, "blocked" if uncertain else "released"
        )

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
        return acquire_package_lease(
            db, job.package_name, "browser", job.id, job.account_identity_hash
        )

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
            action = actions[index]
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
                if job.cancel_requested or utc_now() >= _aware(job.deadline_at):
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
                try:
                    preflight_browser_action(db, job, session, action=action)
                    if action["action"] in MUTATING_BROWSER_ACTIONS:
                        observed = verify_console_identity(page, job, session)
                        if not job.console_identity:
                            job.console_identity = observed
                except BrowserGateError as exc:
                    self._finish_gate_failure(db, job, str(exc))
                    db.commit()
                    return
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
                    if result.get("intervention") or result.get("confirmation"):
                        intervention = result.get("intervention") or {
                            "type": "developer_confirmation",
                            "message": result["confirmation"],
                        }
                        job.state = (
                            "awaiting_manual_intervention"
                            if result.get("intervention")
                            else "awaiting_confirmation"
                        )
                        job.progress = intervention["message"]
                        # Any pause revokes the current authorization; resuming needs a fresh one.
                        job.authorization_sequence += 1
                        job.worker_id, job.lease_expires_at = None, None
                        db.add(
                            ManualInterventionRequest(
                                application_id=job.application_id,
                                session_id=job.session_id,
                                job_id=job.id,
                                intervention_type=intervention["type"],
                                message=intervention["message"],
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
                    current_uncertain = action["action"] in MUTATING_BROWSER_ACTIONS
                    attempt.state, attempt.completed_at = (
                        "unknown" if current_uncertain else "failed",
                        utc_now(),
                    )
                    db.flush()
                    # Earlier completed mutations keep the outcome uncertain even if this
                    # failing action was read-only.
                    uncertain = current_uncertain or browser_job_has_uncertain_mutation(db, job.id)
                    job.state = "unknown" if uncertain else "failed"
                    job.error_code = (
                        "browser_page_changed"
                        if str(exc) == "unexpected_origin"
                        else "browser_action_failed"
                    )
                    job.progress = (
                        "Browser action stopped; inspect the Console and evidence before retrying"
                    )
                    attempt.summary = job.progress
                    job.worker_id, job.lease_expires_at = None, None
                    set_owned_lease_state(
                        db,
                        job.package_name,
                        "browser",
                        job.id,
                        "blocked" if uncertain else "released",
                    )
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
                set_owned_lease_state(db, job.package_name, "browser", job.id, "released")
                db.commit()

    @staticmethod
    def _stop_job(
        db: Session, job: BrowserJob, session: BrowserSession, index: int, state: str, code: str
    ) -> None:
        uncertain = browser_job_has_uncertain_mutation(db, job.id)
        job.state, job.error_code = ("unknown", code) if uncertain else (state, code)
        job.progress = (
            "External form state may have changed; inspect before retry"
            if uncertain
            else "Stopped before external form changes"
        )
        job.worker_id, job.lease_expires_at = None, None
        set_owned_lease_state(
            db, job.package_name, "browser", job.id, "blocked" if uncertain else "released"
        )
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
                artifact.relative_path, job.application_id, build.id, artifact.sha256
            ):
                raise RuntimeError("artifact_path_invalid")
            if artifact.sha256 != manifest.artifact_sha256:
                raise RuntimeError("artifact_changed")
            # verified_path re-hashes the stored file and refuses symlinks or traversal.
            return verified_path(
                Path(settings.build_artifact_dir).expanduser(),
                artifact.relative_path,
                manifest.artifact_sha256,
            )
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
        from fastapi import HTTPException as _HTTPException

        from backend.api.routes import _asset_path
        from backend.builds.artifacts import sha256_file

        try:
            # Same containment and symlink rules as asset downloads.
            path = _asset_path(asset)
        except (_HTTPException, RuntimeError) as exc:
            raise RuntimeError("asset_path_invalid") from exc
        if not path.is_file() or sha256_file(path) != asset.sha256:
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
    identity = _email_hash(payload.account_email)
    profile.account_identity_hash = identity
    session.account_identity_hash = identity
    # Typed confirmation is only developer-confirmed; the worker upgrades it to
    # independently verified when the browser's own account control shows this account.
    profile.account_identity_source = IDENTITY_DEVELOPER
    session.account_identity_source = IDENTITY_DEVELOPER
    session.account_verified_at = utc_now()
    apply_observed_identity(db, session)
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
            state=session.account_identity_source,
            details={"profile_id": profile.id, "identity_hash_prefix": identity[:12]},
        )
    )
    db.commit()
    return {
        "profile_id": profile.id,
        "account_verified": True,
        "account_identity_status": _identity_status(
            session.account_identity_hash, session.account_identity_source
        ),
        "independently_verified": session.account_identity_source == IDENTITY_VERIFIED,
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
    if payload.mode == "live" and app.simulated:
        raise HTTPException(
            status_code=409,
            detail="Simulated applications are isolated from Google Play and Play Console",
        )
    # An unknown package never matches: the package must come from verified analysis.
    require_package(db, app, payload.package_name)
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
    # Health checks never override a close request, a terminal state, or a session
    # the worker is still opening (that would discard the worker's result).
    observable = row.state in {"active", "manual_auth_required"}
    if not handle:
        if row.state == "active":
            row.state, row.last_error_code = "manual_auth_required", "browser_handle_unavailable"
            row.worker_id = None
            row.lease_generation += 1
    elif observable:
        _playwright, _context, page = handle
        # Only page.url is read here: Playwright objects belong to the worker thread.
        parsed = urlsplit(page.url)
        try:
            origin, _path = _safe_console_url(
                page.url, allow_auth=parsed.hostname == "accounts.google.com"
            )
        except HTTPException:
            origin = None
            row.state, row.last_error_code = "close_requested", "browser_origin_rejected"
            row.cancel_requested = True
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
            row.state = "active"
            if row.last_error_code in {"manual_google_auth_required", "browser_handle_unavailable"}:
                row.last_error_code = None
        row.last_health_check_at = utc_now()
    db.commit()
    return {
        **_session_json(row),
        "external_request_made": True,
        "health_status": row.state,
        "browser_handle_available": bool(handle),
        "blocked_request_summary": dict(
            sorted(getattr(worker.runtime, "blocked_requests", {}).items())[:20]
        )
        if worker
        else {},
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
    if row.execution_mode == "live" and row.state != "closed":
        # Failed sessions may still own an open window; the worker closes the handle.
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
    if payload.mode == "live" and app.simulated:
        raise HTTPException(
            status_code=409,
            detail="Simulated applications are isolated from Google Play and Play Console",
        )
    if (
        not session
        or session.application_id != application_id
        or not application_package(db, app)
        or session.package_name != application_package(db, app)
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
    mutating = any(item["action"] in MUTATING_BROWSER_ACTIONS for item in actions)
    expected_identity = None
    if (
        payload.mode == "live"
        and mutating
        and (
            not payload.console_developer_id
            or (payload.workflow_type != "application_registration" and not payload.console_app_id)
        )
    ):
            raise HTTPException(
                status_code=422,
                detail="Live plans that change Play Console must name the approved developer "
                "account ID and app ID (console_developer_id, console_app_id)",
            )
    if payload.console_developer_id or payload.console_app_id:
        if payload.workflow_type == "application_registration" and payload.console_app_id:
            raise HTTPException(
                status_code=422, detail="Application registration cannot target an existing app"
            )
        expected_identity = {
            "developer_id": payload.console_developer_id,
            "app_id": payload.console_app_id,
            "source": "approved_plan",
        }
    fingerprint = _hash(
        {
            "session_id": session.id,
            "package_name": session.package_name,
            "console_identity": expected_identity,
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
        console_identity=expected_identity,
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
    reapproval = job.state == "awaiting_reapproval"
    if (
        not session
        or job.state not in {"prepared", "awaiting_reapproval"}
        or payload.fingerprint != job.plan_fingerprint
    ):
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
            or session.account_identity_source == IDENTITY_MISMATCH
            or _aware(session.deadline_at) <= utc_now()
            or _aware(job.deadline_at) <= utc_now()
        ):
            raise HTTPException(
                status_code=409,
                detail="Live mode, account identity, session, or deadline changed after preview",
            )
        if reapproval:
            last_auth = db.scalar(
                select(ManualInterventionRequest.requested_at)
                .where(
                    ManualInterventionRequest.job_id == job.id,
                    ManualInterventionRequest.intervention_type == "authentication",
                )
                .order_by(ManualInterventionRequest.requested_at.desc())
                .limit(1)
            )
            verified_at = _aware(session.account_verified_at)
            if last_auth and (not verified_at or verified_at <= _aware(last_auth)):
                raise HTTPException(
                    status_code=409,
                    detail="Confirm the selected account again after manual Google authentication",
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
    row = db.scalar(
        select(BrowserApproval).where(
            BrowserApproval.job_id == job.id,
            BrowserApproval.plan_fingerprint == job.plan_fingerprint,
        )
    )
    if row is None:
        row = BrowserApproval(
            job_id=job.id,
            plan_fingerprint=job.plan_fingerprint,
            approved_by=user,
            expires_at=expires,
        )
        db.add(row)
    # One approval row per plan; each approval is bound to the current authorization
    # sequence, so an approval granted before an intervention can never authorize after it.
    row.manifest_id, row.compliance_report_id = job.manifest_id, job.compliance_report_id
    row.package_name, row.execution_mode = job.package_name, job.execution_mode
    row.account_identity_hash = job.account_identity_hash
    row.approved_by, row.developer_authorized = user, True
    row.authorized_sequence, row.expires_at = job.authorization_sequence, expires
    row.approved_at = utc_now()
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
        job.state, job.progress = (
            "queued",
            "Re-authorized after intervention; queued to resume"
            if reapproval
            else "Queued for visible Playwright execution",
        )
    db.add(
        SanitizedAuditLog(
            application_id=application_id,
            actor=user,
            action="console_browser_plan_reapproved" if reapproval else "console_browser_plan_approved",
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
    if job.state not in {"queued", "running", *PAUSED_JOB_STATES}:
        raise HTTPException(status_code=409, detail="Browser job is not cancellable")
    job.cancel_requested = True
    if job.state != "running":
        mutation_done = browser_job_has_uncertain_mutation(db, job.id)
        job.state = "unknown" if mutation_done else "cancelled"
        set_owned_lease_state(
            db, job.package_name, "browser", job.id, "blocked" if mutation_done else "released"
        )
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
    lease = current_lease(db, job.package_name)
    binding_ok = (
        manifest is not None
        and manifest.fingerprint == payload.manifest_fingerprint
        and manifest.package_name == job.package_name
    ) or (manifest is None and payload.plan_fingerprint == job.plan_fingerprint)
    if (
        job.state not in {"unknown", "blocked"}
        or job.execution_mode != "live"
        or job.workflow_type not in {"application_registration", "compliance", "store_listing"}
        or not binding_ok
        or payload.package_name != job.package_name
        or not lease
        or lease.owner_kind != "browser"
        or lease.owner_id != job.id
        or lease.state != "blocked"
    ):
        raise HTTPException(
            status_code=409,
            detail="Only a blocked, uncertain live browser workflow bound to this exact plan or release can be reconciled",
        )
    if payload.observed_status == "manifest_matches" and manifest is None:
        raise HTTPException(
            status_code=422,
            detail="Workflows without a release manifest can only confirm no change or remain unresolved",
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
        manifest_id=manifest.id if manifest else None,
        browser_job_id=job.id,
        package_name=job.package_name,
        manifest_fingerprint=manifest.fingerprint if manifest else None,
        plan_fingerprint=job.plan_fingerprint,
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
        job.progress = "Developer confirmed Console state matches the approved manifest using recorded evidence"
        release_blocked_lease_after_reconciliation(db, job.package_name, "browser", job.id)
    elif payload.observed_status == "no_change_confirmed":
        job.state, job.error_code = "failed", "manual_reconciliation_confirmed_no_change"
        job.progress = "Developer confirmed no Console change remains; prepare a fresh approved plan before retry"
        release_blocked_lease_after_reconciliation(db, job.package_name, "browser", job.id)
    else:
        job.state, job.error_code = "unknown", "manual_reconciliation_unresolved"
        job.progress = "Review did not establish the external outcome; the package remains blocked"
    db.add(
        SanitizedAuditLog(
            application_id=application_id,
            actor=user,
            action="console_browser_manual_reconciliation",
            state=payload.observed_status,
            fingerprint=manifest.fingerprint if manifest else job.plan_fingerprint,
            details={"job_id": job.id, "package_name": job.package_name,
                     "evidence_ids": [item.id for item in evidence_rows],
                     "package_lock_released": record.lock_released},
        )
    )
    db.commit()
    return {"id": record.id, "job_id": job.id,
        "manifest_fingerprint": manifest.fingerprint if manifest else None,
        "plan_fingerprint": job.plan_fingerprint,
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
    if job.state not in {"awaiting_confirmation", "awaiting_manual_intervention"}:
        raise HTTPException(status_code=409, detail="Browser job is not waiting for this intervention")
    if payload.decision in {"continue", "manual_action_completed"}:
        if payload.decision == "manual_action_completed" and (
            intervention.intervention_type != "developer_confirmation"
        ):
            raise HTTPException(
                status_code=422,
                detail="Manual action completion applies only to an explicit developer-confirmation checkpoint",
            )
        if intervention.intervention_type == "authentication" and (
            not session or session.state != "active" or not session.account_identity_hash
        ):
            raise HTTPException(
                status_code=409,
                detail="Authenticate manually and verify the selected account before continuing",
            )
        # Resolving an intervention never resumes execution by itself: the developer must
        # re-approve the unchanged plan, which rechecks account, session, evidence and lease.
        job.authorization_sequence += 1
        job.state, job.progress = (
            "awaiting_reapproval",
            "Intervention resolved; re-approve the unchanged plan to resume",
        )
        if intervention.intervention_type != "authentication":
            # A sign-in interruption means the action never completed (for example a
            # navigation that landed on sign-in): it is re-run, not skipped.
            job.next_action_index += 1
    else:
        job.cancel_requested = True
        mutation_done = browser_job_has_uncertain_mutation(db, job.id)
        job.state = "unknown" if mutation_done else "cancelled"
        set_owned_lease_state(
            db, job.package_name, "browser", job.id, "blocked" if mutation_done else "released"
        )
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
