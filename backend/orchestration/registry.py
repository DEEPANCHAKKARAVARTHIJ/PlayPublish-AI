"""Registry of reusable agents.

Each agent wraps an existing persistent service. The registry describes contracts
(inputs, outputs, modes, checks, approvals, cost, retry, timeout, cancellation,
recovery) so the engine, the API and the dashboard all read the same definitions.
"""

from __future__ import annotations

import importlib.util
import shutil
from collections.abc import Callable
from dataclasses import asdict, dataclass, field

from backend.settings import settings

EXECUTION_MODES = ("simulated", "local", "live_preparation")
MODE_DESCRIPTIONS = {
    "simulated": (
        "Deterministic fixture evidence and explicitly simulated build artifacts. "
        "No network, Google, GitHub, Docker or paid AI request is made. Outputs can "
        "never qualify for a release manifest or live publishing."
    ),
    "local": (
        "Real local operations: read-only GitHub acquisition, static analysis, isolated "
        "builds, deterministic assets, compliance preparation and publishing dry-run "
        "checks. No Google Play mutation is possible."
    ),
    "live_preparation": (
        "Everything in local mode, then prepares (never executes) an internal-testing "
        "release. Every Google Play or Console mutation still needs its own fresh, "
        "operation-bound approval in the Publishing or Play Console workspace."
    ),
}


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int
    backoff_seconds: int
    backoff_multiplier: float = 2.0
    # Unknown external outcomes are never retried regardless of this policy.
    retryable_errors: tuple[str, ...] = ("transient_failure",)

    def delay(self, attempt: int) -> int:
        return int(self.backoff_seconds * (self.backoff_multiplier ** max(attempt - 1, 0)))


@dataclass(frozen=True)
class Capability:
    available: bool
    detail: str
    missing: tuple[str, ...] = ()

    def as_dict(self) -> dict:
        return {"available": self.available, "detail": self.detail, "missing": list(self.missing)}


@dataclass(frozen=True)
class AgentSpec:
    key: str
    name: str
    description: str
    service: str
    inputs: tuple[str, ...]
    outputs: tuple[str, ...]
    modes: tuple[str, ...]
    validation: tuple[str, ...]
    approvals: tuple[str, ...]
    cost: str
    retry: RetryPolicy
    timeout_seconds: int
    cancellation: str
    recovery: str
    external_mutation: bool = False
    resource: str | None = None
    capability: Callable[[str], Capability] = field(default=lambda mode: Capability(True, "Local"))
    estimate: Callable[[dict], dict] = field(default=lambda options: {"usd": 0.0, "basis": "No paid operation"})

    def describe(self, mode: str | None = None) -> dict:
        data = asdict(self)
        data.pop("capability")
        data.pop("estimate")
        data["retry"] = asdict(self.retry)
        if mode:
            data["capability"] = self.capability(mode).as_dict()
        return data


def _always(mode: str) -> Capability:
    return Capability(True, "Runs locally without external services")


def _github(mode: str) -> Capability:
    if mode == "simulated":
        return Capability(True, "Uses the built-in deterministic fixture repository")
    return Capability(
        True,
        "Read-only GitHub REST access; private repositories need GITHUB_TOKEN",
    )


def _build(mode: str) -> Capability:
    if mode == "simulated":
        return Capability(True, "Produces an explicitly simulated, non-publishable artifact")
    missing = []
    if not settings.build_worker_image:
        missing.append("BUILD_WORKER_IMAGE (administrator-provisioned, digest pinned)")
    if not settings.build_validator_image:
        missing.append("BUILD_VALIDATOR_IMAGE (independent trusted validator)")
    if not shutil.which("docker"):
        missing.append("Docker CLI on the backend host")
    if missing:
        return Capability(False, "Isolated Android build environment is not configured", tuple(missing))
    return Capability(True, "Isolated build worker and validator images are configured")


def _listing(mode: str) -> Capability:
    if settings.ai_mode == "mock":
        return Capability(True, "Deterministic mock generation (English locales only, no cost)")
    if mode == "simulated":
        return Capability(
            False,
            "Simulated workflows never start paid generation; set AI_MODE=mock",
            ("AI_MODE=mock for simulated runs",),
        )
    if not settings.openai_api_key:
        return Capability(False, "OpenAI mode requires a backend API key", ("OPENAI_API_KEY",))
    return Capability(True, "Provider generation with per-run cost authorization")


def _listing_estimate(options: dict) -> dict:
    if settings.ai_mode == "mock":
        return {"usd": 0.0, "basis": "Mock generation has no provider cost"}
    locales = max(len(options.get("listing_languages") or ["en-US"]), 1)
    per = float(settings.ai_max_generation_cost_usd)
    return {
        "usd": round(per * locales, 4),
        "basis": f"{locales} locale(s) x configured per-generation ceiling ${per:.4f}",
        "per_operation_usd": per,
    }


def _creative(mode: str) -> Capability:
    capture = "ADB available" if shutil.which("adb") else "ADB unavailable; gameplay capture is skipped"
    return Capability(True, f"Deterministic Pillow rendering; {capture}")


def _google_play(mode: str) -> Capability:
    if mode != "live_preparation":
        return Capability(True, "Manifest and dry-run checks only; no Google request")
    if settings.google_play_mode != "live":
        return Capability(
            False,
            "Live preparation needs an operator-provisioned live Publishing API mode",
            ("GOOGLE_PLAY_MODE=live", "verified connection", "GOOGLE_PLAY_LIVE_TEST_PACKAGES"),
        )
    return Capability(True, "Live connection configured; mutations still need per-operation approval")


def _browser(mode: str) -> Capability:
    available = importlib.util.find_spec("playwright") is not None
    detail = (
        "Readiness review only; the orchestrator never opens a browser"
        if available
        else "Playwright not installed; readiness review only"
    )
    return Capability(True, detail)


AGENTS: dict[str, AgentSpec] = {
    spec.key: spec
    for spec in (
        AgentSpec(
            key="github_repository",
            name="GitHub Repository Agent",
            description="Validates the connected repository and resolves the exact commit SHA.",
            service="backend.integrations.github / repository routes",
            inputs=("application", "repository URL", "branch or commit selection"),
            outputs=("repository connection", "exact 40-character commit SHA"),
            modes=EXECUTION_MODES,
            validation=("fixed api.github.com host", "commit present in selected branch history"),
            approvals=(),
            cost="None",
            retry=RetryPolicy(3, 15),
            timeout_seconds=120,
            cancellation="Stops before the next request; no external state is changed",
            recovery="Idempotent re-resolution; a changed SHA invalidates downstream outputs",
            capability=_github,
        ),
        AgentSpec(
            key="android_analyzer",
            name="Android Analyzer Agent",
            description="Runs the static Android analyzer through the persistent analysis queue.",
            service="backend.workers.analysis / backend.analyzer.android",
            inputs=("repository connection", "exact commit SHA"),
            outputs=("analysis report bound to the commit",),
            modes=EXECUTION_MODES,
            validation=("report commit equals run commit", "no repository code executed"),
            approvals=(),
            cost="None",
            retry=RetryPolicy(3, 30),
            timeout_seconds=settings.analysis_timeout_seconds + 120,
            cancellation="Propagates cancel_requested to the analysis job",
            recovery="Existing report for the same commit is reused; worker lease recovery requeues",
            capability=_always,
        ),
        AgentSpec(
            key="android_build_signing",
            name="Android Build and Signing Agent",
            description="Queues isolated release builds with an approved signing profile and checks validation.",
            service="backend.workers.builds / backend.builds",
            inputs=("analysis report", "build configuration", "signing profile"),
            outputs=("validated, signed AAB artifact (or explicitly simulated artifact)",),
            modes=EXECUTION_MODES,
            validation=(
                "independent validator image results",
                "upload certificate matches the approved profile",
                "simulated artifacts are never publishable",
            ),
            approvals=("release_signing",),
            cost="Local compute only",
            retry=RetryPolicy(2, 60),
            timeout_seconds=settings.build_timeout_seconds + 300,
            cancellation="Propagates cancel_requested to the build job",
            recovery="Reuses an active or completed build for the same commit and configuration",
            resource="build_slot",
            capability=_build,
        ),
        AgentSpec(
            key="store_listing",
            name="Store Listing and ASO Agent",
            description="Generates listing drafts from confirmed facts through the shared AI budget service.",
            service="backend.listings / store-listing routes / backend.ai_usage",
            inputs=("analysis-bound game profile", "listing languages"),
            outputs=("listing version per locale", "checksum-bound listing approval"),
            modes=EXECUTION_MODES,
            validation=("listing commit equals run commit", "metadata limits", "approved checksum"),
            approvals=("ai_generation_cost", "store_listing"),
            cost="Mock: $0. OpenAI: bounded by AI_MAX_GENERATION_COST_USD and the monthly budget",
            retry=RetryPolicy(2, 30),
            timeout_seconds=600,
            cancellation="Not started generations are skipped; in-flight provider calls settle conservatively",
            recovery="Idempotency keys return the existing version instead of paying twice",
            capability=_listing,
            estimate=_listing_estimate,
        ),
        AgentSpec(
            key="creative_assets",
            name="Creative Asset Agent",
            description="Renders deterministic icons/feature graphics and optionally captures gameplay.",
            service="backend.creative_assets / asset routes / capture worker",
            inputs=("application", "creative template", "optional validated APK + device"),
            outputs=("immutable asset versions", "checksum-bound asset approvals"),
            modes=EXECUTION_MODES,
            validation=("technical image checks", "SHA-256 integrity", "capture provenance"),
            approvals=("creative_asset",),
            cost="Local compute only",
            retry=RetryPolicy(2, 10),
            timeout_seconds=300,
            cancellation="Stops before the next render; captures use the existing cancel endpoint",
            recovery="Content-addressed storage deduplicates identical renders",
            resource="device",
            capability=_creative,
        ),
        AgentSpec(
            key="compliance",
            name="Compliance Agent",
            description="Prepares the evidence-bound compliance report and waits for developer confirmations.",
            service="backend.compliance",
            inputs=("analysis report", "optional AAB checksum", "developer confirmations"),
            outputs=("compliance report", "internal compliance approval"),
            modes=EXECUTION_MODES,
            validation=("report bound to the run's analysis", "fresh approval fingerprint"),
            approvals=("compliance_confirmation",),
            cost="None (optional AI suggestions use the shared budget)",
            retry=RetryPolicy(2, 10),
            timeout_seconds=300,
            cancellation="Stops before creating a report",
            recovery="Existing report bound to the same analysis is reused",
            capability=_always,
        ),
        AgentSpec(
            key="quality_assurance",
            name="Quality Assurance Agent",
            description="Cross-checks every output against the exact commit, checksums and approvals.",
            service="backend.orchestration.steps (read-only checks over existing records)",
            inputs=("all upstream output references",),
            outputs=("QA findings", "release readiness summary"),
            modes=EXECUTION_MODES,
            validation=("same application", "same commit", "fresh approvals", "no simulated evidence in live paths"),
            approvals=(),
            cost="None",
            retry=RetryPolicy(1, 0),
            timeout_seconds=120,
            cancellation="Read-only; stops immediately",
            recovery="Pure function of persisted records; safe to re-run",
            capability=_always,
        ),
        AgentSpec(
            key="google_play_api",
            name="Google Play API Agent",
            description="Builds release manifests, runs dry-run checks and prepares internal-testing operations.",
            service="backend.publishing / backend.google_play",
            inputs=("validated AAB", "approved listing", "approved assets", "approved compliance report"),
            outputs=("release manifest (or simulated manifest)", "dry-run report", "prepared operation plan"),
            modes=EXECUTION_MODES,
            validation=("existing manifest evidence gates", "internal track only", "no production rollout"),
            approvals=("external_api_mutation", "edit_commit", "manual_reconciliation"),
            cost="None",
            retry=RetryPolicy(1, 0),
            timeout_seconds=300,
            cancellation="Preparation only; never cancels an in-flight Google operation",
            recovery="Unknown external outcomes block the run until manual reconciliation; never retried",
            external_mutation=False,
            capability=_google_play,
        ),
        AgentSpec(
            key="play_console_browser",
            name="Play Console Browser Agent",
            description="Reviews Console browser readiness and lists manual Console tasks; never opens a browser.",
            service="backend.console_agent",
            inputs=("application", "package", "browser readiness"),
            outputs=("manual Console task list", "browser readiness summary"),
            modes=EXECUTION_MODES,
            validation=("live mode gated by backend configuration", "per-plan approval in the Console workspace"),
            approvals=("browser_action", "manual_reconciliation"),
            cost="None",
            retry=RetryPolicy(1, 0),
            timeout_seconds=60,
            cancellation="Read-only",
            recovery="Read-only; safe to re-run",
            resource="browser_session",
            capability=_browser,
        ),
    )
}


def agent(key: str) -> AgentSpec:
    return AGENTS[key]
