"""Phase 12 (real Android acceptance) readiness diagnostics. Read-only and non-mutating.

    python scripts/phase12_readiness.py [--database-url sqlite:///./playpublish.db] [--json out.json]

Every check only detects. Nothing is installed, no SDK license is accepted, no container
is started, no Google authentication or Google Play request is made, no paid AI call is
made, and no secret value, key path or credential file content is printed. A check that
cannot be verified locally is reported as "unverified", never as ready.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

READY, MISSING, UNVERIFIED = "ready", "missing", "unverified"


def check(item: str, state: str, detail: str, action: str) -> dict:
    return {"item": item, "state": state, "detail": detail, "next_action": action}


def _docker_image_present(reference: str | None) -> bool | None:
    docker = shutil.which("docker")
    if not docker or not reference:
        return None
    try:
        result = subprocess.run(
            [docker, "image", "inspect", "--format", "{{.Id}}", reference],
            capture_output=True, timeout=20, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.returncode == 0


def _lock_drift(lock_path: Path) -> list[str]:
    import re
    from importlib import metadata

    drift = []
    for line in lock_path.read_text(encoding="utf-8").splitlines():
        match = re.match(r"^([A-Za-z0-9_.-]+)==([^ ;]+)", line)
        if not match:
            continue
        name, version = match.group(1), match.group(2).rstrip("\\").strip()
        if name.lower() in {"uvloop"} and os.name == "nt":
            continue  # Linux-only optional dependency
        try:
            installed = metadata.version(name)
        except metadata.PackageNotFoundError:
            drift.append(f"{name} missing")
            continue
        if installed != version:
            drift.append(f"{name} {installed} (lock {version})")
    return drift


def run(database_url: str | None) -> list[dict]:
    from sqlalchemy import create_engine, func, select
    from sqlalchemy.orm import Session

    from backend.builds.environment import detect_environment
    from backend.builds.images import is_immutable_image_reference
    from backend.settings import settings

    env = detect_environment()
    results: list[dict] = []
    node = shutil.which("node")
    node_version = None
    if node:
        try:
            node_version = subprocess.run([node, "--version"], capture_output=True, text=True, timeout=15, check=False).stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            node_version = None
    results.append(check(
        "Python and Node.js", READY if sys.version_info >= (3, 11) and node_version else MISSING,
        f"Python {sys.version.split()[0]}; Node.js {node_version or 'not found'}",
        "Install Python 3.11+ (CI uses 3.12) and Node.js 22+.",
    ))
    drift = _lock_drift(REPO / "requirements" / "runtime.lock")
    results.append(check(
        "Locked dependencies", READY if not drift else UNVERIFIED,
        "Installed packages match requirements/runtime.lock" if not drift
        else f"{len(drift)} package(s) differ from the lock: " + ", ".join(drift[:6]) + (", ..." if len(drift) > 6 else ""),
        "Use a project virtual environment installed from the lock (see docs/user-setup-guide.md).",
    ))
    usage = shutil.disk_usage(REPO)
    results.append(check(
        "Disk space", READY if usage.free > 20 * 1024**3 else MISSING,
        f"{usage.free // 1024**3} GiB free on the repository volume",
        "Android images, Gradle caches and artifacts need at least 20 GiB free.",
    ))
    results.append(check(
        "Local configuration (.env)", READY if (REPO / ".env").is_file() else MISSING,
        ".env present" if (REPO / ".env").is_file() else "No .env file; the API cannot start without APP_USERNAME, APP_PASSWORD and APP_AUTH_SECRET",
        "Copy .env.example to .env and set the required values (never commit it).",
    ))
    from backend.integrations.github import token_is_configured
    from backend.security.signing_secrets import bindings

    results.append(check(
        "GitHub connectivity configuration", READY if token_is_configured() else UNVERIFIED,
        "GITHUB_TOKEN configured" if token_is_configured() else "No GITHUB_TOKEN: public repositories only",
        "For private game repositories set a fine-grained read-only Contents/Metadata token.",
    ))
    bound = bindings()
    results.append(check(
        "Signing secret bindings", READY if bound else MISSING,
        f"{len(bound)} PLAYPUBLISH_SIGNING_* reference(s) bound; "
        f"{sum(1 for name in bound if os.environ.get(name))} present in the environment",
        "Set PLAYPUBLISH_SIGNING_* variables and bind them in SIGNING_SECRET_BINDINGS.",
    ))
    java = env.get("java") or {}
    results.append(check(
        "Java runtime", READY if java.get("available") else MISSING,
        f"Host JDK {java.get('version') or 'not detected'} (needed for keytool/jarsigner signing)",
        "Install a JDK 17+ on the backend host; builds themselves use the worker image JDK.",
    ))
    sdk = env.get("android_sdk") or {}
    results.append(check(
        "Android SDK", READY if sdk.get("available") else MISSING,
        "Platforms: " + (", ".join(sdk.get("platform_versions", [])) or "none detected"),
        "Install the Android SDK command-line tools; set ANDROID_SDK_ROOT (for apksigner/adb on the host).",
    ))
    results.append(check(
        "Gradle", UNVERIFIED,
        "Gradle runs from the fixture repository's wrapper inside the isolated worker image",
        "Verified only by a real build in Phase 12 (the approved fixture must include gradlew).",
    ))
    docker = bool(env.get("docker_available")) or bool(shutil.which("docker"))
    results.append(check(
        "Docker runtime", READY if docker else MISSING,
        "Docker CLI detected" if docker else "Docker CLI not found",
        "Install Docker Engine/Desktop; the backend user must be able to run containers.",
    ))
    for label, value, variable in (
        ("Trusted Android build image", settings.build_worker_image, "BUILD_WORKER_IMAGE"),
        ("Independent validation image", settings.build_validator_image, "BUILD_VALIDATOR_IMAGE"),
    ):
        if not value:
            results.append(check(label, MISSING, f"{variable} is not set",
                                 f"Build from build-worker/ or artifact-validator/ on a digest-pinned base and set {variable} to the image ID."))
            continue
        present = _docker_image_present(value)
        results.append(check(
            label,
            READY if present and is_immutable_image_reference(value) else UNVERIFIED,
            f"{variable} is immutable: {is_immutable_image_reference(value)}; present locally: {present}",
            "Rebuild the image if it is not present; never use a mutable tag.",
        ))
    fixture = os.environ.get("ANDROID_FIXTURE_REPOSITORY")
    results.append(check(
        "Approved Android fixture repository", READY if fixture and os.environ.get("ANDROID_FIXTURE_COMMIT_SHA") else MISSING,
        "ANDROID_FIXTURE_REPOSITORY and ANDROID_FIXTURE_COMMIT_SHA " + ("set" if fixture else "not set"),
        "Choose a small public Android repository you are authorized to build and pin its commit SHA.",
    ))
    from backend.builds.environment import _sdk_path, sdk_tool

    adb_path = sdk_tool("adb", "platform-tools")
    emulator = sdk_tool("emulator", "emulator")
    avds: list[str] = []
    if emulator:
        try:
            listing = subprocess.run([emulator, "-list-avds"], capture_output=True, text=True, timeout=30, check=False)
            avds = [line.strip() for line in listing.stdout.splitlines() if line.strip() and not line.startswith("INFO")]
        except (OSError, subprocess.TimeoutExpired):
            avds = []
    sdk_root = _sdk_path()
    build_tools = sorted(item.name for item in (sdk_root / "build-tools").iterdir()) if sdk_root and (sdk_root / "build-tools").is_dir() else []
    results.append(check(
        "Android build-tools", READY if build_tools else MISSING,
        "Versions: " + (", ".join(build_tools) or "none") + (
            "; ANDROID_SDK_ROOT is not set (default location detected)" if sdk_root and not os.environ.get("ANDROID_SDK_ROOT") else ""
        ),
        "Install build-tools (apksigner, zipalign) with the SDK Manager; set ANDROID_SDK_ROOT for host signing tools.",
    ))
    devices: list[str] = []
    if adb_path:
        try:
            output = subprocess.run([adb_path, "devices"], capture_output=True, text=True, timeout=15, check=False).stdout
            devices = [line.split()[0] for line in output.splitlines()[1:] if line.strip().endswith("device")]
        except (OSError, subprocess.TimeoutExpired):
            devices = []
    results.append(check(
        "ADB and emulator", READY if adb_path and devices else (UNVERIFIED if adb_path else MISSING),
        f"adb: {'found' if adb_path else 'missing'}; emulator binary: {'found' if emulator else 'missing'}; "
        f"AVDs: {', '.join(avds) or 'none'}; online devices: {len(devices)}",
        "Start a disposable emulator (or connect an authorized test device) before capture.",
    ))
    results.append(check(
        "OpenAI configuration",
        UNVERIFIED if settings.ai_mode == "openai" and settings.openai_api_key else MISSING,
        f"AI_MODE={settings.ai_mode}; key configured: {bool(settings.openai_api_key)}; no call was made",
        "Set AI_MODE=openai, OPENAI_API_KEY, OPENAI_MODEL and prices; a live call needs explicit cost authorization.",
    ))
    credentials = settings.google_play_credentials_file
    results.append(check(
        "Google Play API credentials",
        UNVERIFIED if credentials and Path(credentials).expanduser().is_file() else MISSING,
        f"Credential reference configured: {bool(credentials)}; file present: "
        f"{bool(credentials and Path(credentials).expanduser().is_file())}; content not read",
        "Create a service account with access to the test app only; never commit the key.",
    ))
    allowlist = [item for item in settings.google_play_live_test_packages.split(",") if item.strip()]
    results.append(check(
        "Authorized existing test application", UNVERIFIED if allowlist else MISSING,
        f"GOOGLE_PLAY_LIVE_TEST_PACKAGES lists {len(allowlist)} package(s); ownership is not verifiable offline",
        "Allowlist exactly one existing internal-testing app you own; production stays disabled.",
    ))
    try:
        from backend.console_agent import browser_readiness

        browser = browser_readiness()
    except Exception:  # noqa: BLE001
        browser = {}
    results.append(check(
        "Play Console browser configuration",
        UNVERIFIED if browser.get("browser_binary_available") else MISSING,
        f"Playwright: {bool(browser.get('playwright_available'))}; Chromium: {bool(browser.get('browser_binary_available'))}; "
        f"CONSOLE_BROWSER_LIVE_ENABLED={settings.console_browser_live_enabled}",
        "Install Playwright Chromium; sign in manually in the visible browser during Phase 12 only.",
    ))
    if database_url:
        from backend.database.models import ScreenshotScenario, SigningProfile
        from backend.maintenance import integrity

        try:
            state = integrity(database_url)
            results.append(check(
                "Database and migrations",
                READY if state["integrity_check"] == "ok" and state["migration_up_to_date"] else MISSING,
                f"{state['dialect']}; integrity {state['integrity_check']}; migration "
                f"{state['migration_current'] or 'none (pre-migration database)'} of {state['migration_head']}",
                "Back up and move aside a pre-migration database, then start the API to create the schema.",
            ))
            if state["migration_current"] is None:
                database_url = None
        except Exception as exc:  # noqa: BLE001
            results.append(check("Database and migrations", MISSING, f"Unreadable ({type(exc).__name__})",
                                 "Check DATABASE_URL."))
            database_url = None
    if database_url:

        engine = create_engine(database_url)
        try:
            with Session(engine) as db:
                profiles = db.scalar(select(func.count()).select_from(SigningProfile).where(
                    SigningProfile.keystore_path.is_not(None), SigningProfile.certificate_sha256.is_not(None)))
                approved = db.scalar(select(func.count()).select_from(SigningProfile).where(
                    SigningProfile.production_approved_at.is_not(None), SigningProfile.test_only.is_(False)))
                scenarios = db.scalar(select(func.count()).select_from(ScreenshotScenario))
        except Exception as exc:  # noqa: BLE001
            profiles = approved = scenarios = None
            results.append(check("Database", MISSING, f"Could not read the database ({type(exc).__name__})",
                                 "Run the API once so migrations create the schema."))
        finally:
            engine.dispose()
        if profiles is not None:
            results.append(check(
                "Signing profile", READY if profiles and approved else (UNVERIFIED if profiles else MISSING),
                f"{profiles} profile(s) with a verified keystore; {approved} production-approved",
                "Create a profile with PLAYPUBLISH_SIGNING_* references bound in SIGNING_SECRET_BINDINGS.",
            ))
            results.append(check(
                "Screenshot scenario", READY if scenarios else MISSING,
                f"{scenarios} scenario(s) defined",
                "Define and inspect a capture scenario for the fixture app in Creative Assets.",
            ))
    import urllib.request

    try:
        with urllib.request.urlopen("http://127.0.0.1:8000/api/v1/health", timeout=3) as response:
            api_up = response.status == 200
    except OSError:
        api_up = False
    results.append(check(
        "API and worker processes", READY if api_up else MISSING,
        "Local API answers /api/v1/health (analysis, build, capture, publishing, browser and "
        "orchestration workers run inside it)" if api_up else "No API on 127.0.0.1:8000, so no workers are running",
        "Start the API: uvicorn backend.main:app --host 127.0.0.1 --port 8000 --no-proxy-headers",
    ))
    results.append(check(
        "Live acceptance performed", MISSING,
        "No real Android build, device capture, OpenAI call, Google sign-in or Play publishing has been performed",
        "Follow docs/phase12-acceptance-plan.md with explicit approval for each live step.",
    ))
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--database-url", default=os.environ.get("DATABASE_URL"))
    parser.add_argument("--json", type=Path)
    args = parser.parse_args()
    results = run(args.database_url)
    width = max(len(item["item"]) for item in results)
    for item in results:
        print(f"{item['state'].upper():<11} {item['item']:<{width}}  {item['detail']}")
    if args.json:
        args.json.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
