"""Read-only detection of Android build tools and project version compatibility."""

from __future__ import annotations

import os
import platform
import re
import shutil
import subprocess
import tomllib
from pathlib import Path

from backend.builds.images import is_immutable_image_reference
from backend.security.secrets import redact_secrets, strip_comments

AGP_MIN_GRADLE = {
    (9, 4): (9, 6),
    (9, 3): (9, 5),
    (9, 2): (9, 4, 1),
    (9, 1): (9, 3, 1),
    (9, 0): (9, 1),
    (8, 13): (8, 13),
    (8, 12): (8, 13),
    (8, 11): (8, 13),
    (8, 10): (8, 11, 1),
    (8, 9): (8, 11, 1),
    (8, 8): (8, 10, 2),
    (8, 7): (8, 9),
    (8, 6): (8, 7),
    (8, 5): (8, 7),
    (8, 4): (8, 6),
    (8, 3): (8, 4),
    (8, 2): (8, 2),
    (8, 1): (8, 0),
    (8, 0): (8, 0),
}


def _run_version(command: list[str], timeout: float = 4) -> str | None:
    executable = shutil.which(command[0])
    if not executable:
        return None
    safe_env = {"PATH": os.environ.get("PATH", "")}
    for key in (
        "SYSTEMROOT",
        "WINDIR",
        "TEMP",
        "TMP",
        "JAVA_HOME",
        "ANDROID_HOME",
        "ANDROID_SDK_ROOT",
    ):
        if os.environ.get(key):
            safe_env[key] = os.environ[key]
    try:
        result = subprocess.run(
            [executable, *command[1:]],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout,
            check=False,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=safe_env,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    output = redact_secrets(result.stdout, limit=2000).strip()
    return output if result.returncode == 0 or output else None


def _version(text: str | None) -> str | None:
    if not text:
        return None
    match = re.search(r"(?<!\d)(\d+(?:\.\d+){0,3})", text)
    return match.group(1) if match else None


def _memory_available() -> int | None:
    if platform.system() == "Windows":
        try:
            import ctypes

            class MemoryStatus(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            value = MemoryStatus()
            value.dwLength = ctypes.sizeof(value)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(value)):
                return int(value.ullAvailPhys)
        except (AttributeError, OSError):
            return None
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError):
        pass
    return None


def _sdk_path() -> Path | None:
    candidates = [os.environ.get("ANDROID_SDK_ROOT"), os.environ.get("ANDROID_HOME")]
    home = Path.home()
    if platform.system() == "Windows":
        candidates.append(str(home / "AppData/Local/Android/Sdk"))
    else:
        candidates.append(str(home / "Android/Sdk"))
    for candidate in candidates:
        if candidate:
            path = Path(candidate).expanduser()
            if path.is_dir():
                return path.resolve()
    return None


def sdk_tool(name: str, subdirectory: str) -> str | None:
    """An Android SDK tool from PATH, else from the detected SDK (ANDROID_SDK_ROOT,
    ANDROID_HOME or the default install location). Detection only; nothing is installed."""
    found = shutil.which(name)
    if found:
        return found
    sdk = _sdk_path()
    if sdk is None:
        return None
    for candidate in (sdk / subdirectory / f"{name}.exe", sdk / subdirectory / name):
        if candidate.is_file() and not candidate.is_symlink():
            return str(candidate)
    return None


def detect_environment(project_files: dict[str, str] | None = None) -> dict:
    """Detect only; never installs software, downloads packages, or accepts licenses."""
    java_output = _run_version(["java", "-version"])
    java_version = _version(java_output)
    sdk = _sdk_path()
    bundletool_path = shutil.which("bundletool")
    bundletool_jar = os.environ.get("BUNDLETOOL_JAR")
    if not bundletool_path and bundletool_jar and Path(bundletool_jar).is_file():
        bundletool_path = bundletool_jar
    if sdk:
        candidates = list((sdk / "cmdline-tools").glob("*/bin/sdkmanager*"))
        candidates += [sdk / "tools/bin/sdkmanager.bat", sdk / "tools/bin/sdkmanager"]
        sdkmanager_path = next((p for p in candidates if p.is_file()), None)
        build_tools = sorted(
            (p.name for p in (sdk / "build-tools").glob("*") if p.is_dir()),
            key=_version_key,
        )
        platforms = sorted(
            (
                p.name.removeprefix("android-")
                for p in (sdk / "platforms").glob("android-*")
                if p.is_dir()
            ),
            key=_version_key,
        )
    else:
        sdkmanager_path, build_tools, platforms = None, [], []

    detected = {
        "host_os": platform.system().lower(),
        "host_architecture": platform.machine(),
        "java": {"available": bool(java_version), "version": java_version},
        "android_sdk": {
            "available": sdk is not None,
            "path": str(sdk) if sdk else None,
            "sdkmanager_available": sdkmanager_path is not None,
            "build_tools_versions": build_tools,
            "platform_versions": platforms,
        },
        "bundletool": {"available": bundletool_path is not None, "path": bundletool_path},
        "gradle_wrapper": {"available": False, "version": None},
        "android_gradle_plugin": None,
        "kotlin_plugin": None,
        "project_compile_sdk": None,
        "resources": {
            "disk_available_bytes": shutil.disk_usage(Path.cwd()).free,
            "memory_available_bytes": _memory_available(),
        },
        "docker_worker": {
            "docker_available": shutil.which("docker") is not None,
            "image_configured": bool(os.environ.get("BUILD_WORKER_IMAGE")),
            "runtime_probe": None,
        },
        "compatibility": [],
        "installation_or_licenses_modified": False,
    }
    for path, raw in (project_files or {}).items():
        text = strip_comments(raw)
        if path.endswith("libs.versions.toml"):
            try:
                catalog = tomllib.loads(text)
                for plugin in catalog.get("plugins", {}).values():
                    if not isinstance(plugin, dict):
                        continue
                    version = plugin.get("version")
                    version = (
                        version.get("ref") and catalog.get("versions", {}).get(version["ref"])
                        if isinstance(version, dict)
                        else version
                    )
                    if not version:
                        continue
                    if str(plugin.get("id", "")).startswith("com.android.") and not detected[
                        "android_gradle_plugin"
                    ]:
                        detected["android_gradle_plugin"] = str(version)
                    if str(plugin.get("id", "")).startswith("org.jetbrains.kotlin") and not detected[
                        "kotlin_plugin"
                    ]:
                        detected["kotlin_plugin"] = str(version)
            except tomllib.TOMLDecodeError:
                detected["compatibility"].append(f"Gradle version catalog {path} could not be parsed.")
        if path.endswith("gradle-wrapper.properties"):
            match = re.search(r"distributionUrl\s*=.*?/gradle-([0-9][0-9.]*)-(?:bin|all)\.zip", text)
            if match:
                detected["gradle_wrapper"] = {"available": True, "version": match.group(1)}
        if path.endswith(("build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts")):
            if not detected["android_gradle_plugin"]:
                match = re.search(
                    r"com\.android\.(?:application|library|dynamic-feature)[^\n]{0,120}?version\s*[=( ]\s*[\"']([0-9][0-9.]*)",
                    text,
                ) or re.search(r"com\.android\.tools\.build:gradle:([0-9][0-9.]*)", text)
                if match:
                    detected["android_gradle_plugin"] = match.group(1)
            if not detected["kotlin_plugin"]:
                match = re.search(
                    r"org\.jetbrains\.kotlin(?:\.android)?[^\n]{0,120}?version\s*[=( ]\s*[\"']([0-9][0-9.]*)",
                    text,
                )
                if match:
                    detected["kotlin_plugin"] = match.group(1)
        if path.endswith(("build.gradle", "build.gradle.kts")) and detected["project_compile_sdk"] is None:
            match = re.search(r"\bcompileSdk(?:Version)?\s*(?:=\s*)?(\d+)\b", text)
            if match:
                detected["project_compile_sdk"] = match.group(1)
    worker = detected["docker_worker"]
    if worker["docker_available"] and worker["image_configured"]:
        worker["runtime_probe"] = _probe_worker_image(os.environ.get("BUILD_WORKER_IMAGE", ""))
    if worker["image_configured"]:
        worker_java = (worker.get("runtime_probe") or {}).get("java_version")
        if not worker_java:
            detected["compatibility"].append(
                "The configured build worker JDK could not be verified; check the worker image before building."
            )
        java_for_build = worker_java
    else:
        java_for_build = java_version
    _compatibility_warnings(detected, java_for_build, build_tools, platforms)
    compile_sdk = detected["project_compile_sdk"]
    if compile_sdk and platforms and compile_sdk not in platforms:
        detected["compatibility"].append(
            f"The project declares compile SDK {compile_sdk}, but that platform is not installed in the detected SDK."
        )
    return detected


def _probe_worker_image(image: str) -> dict | None:
    docker = shutil.which("docker")
    if not docker or not is_immutable_image_reference(image):
        return None
    try:
        result = subprocess.run(
            [
                docker,
                "run",
                "--rm",
                "--pull=never",
                "--network=none",
                "--read-only",
                "--cap-drop=ALL",
                "--security-opt=no-new-privileges",
                "--pids-limit=64",
                "--memory=512m",
                "--cpus=1",
                "--tmpfs",
                "/tmp:rw,nosuid,nodev,size=32m",  # nosec B108
                image,
                "/bin/sh",
                "-c",
                (
                    "java -version 2>&1; command -v sdkmanager || command -v android || true; "
                    "command -v bundletool || true; "
                    "for d in \"${ANDROID_SDK_ROOT:-}\" \"${ANDROID_HOME:-}\" /opt/android-sdk "
                    "/opt/android-sdk-linux /android-sdk /usr/local/android-sdk /usr/lib/android-sdk; do "
                    "if [ -d \"$d\" ]; then "
                    "for p in \"$d\"/platforms/android-*; do [ -d \"$p\" ] && echo __PLATFORM__${p##*/}; done; "
                    "for p in \"$d\"/build-tools/*; do [ -d \"$p\" ] && echo __BUILD_TOOLS__${p##*/}; done; "
                    "break; fi; done"
                ),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=15,
            check=False,
            text=True,
            encoding="utf-8",
            errors="replace",
            env={key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "WINDIR") if key in os.environ},
        )
    except (OSError, subprocess.TimeoutExpired):
        return {"available": False, "diagnostic": "Worker image probe timed out or failed."}
    output = redact_secrets(result.stdout, limit=2000).strip()
    platforms = re.findall(r"__PLATFORM__android-([0-9.]+)", output)
    build_tools = re.findall(r"__BUILD_TOOLS__([0-9.]+)", output)
    return {
        "available": result.returncode == 0,
        "java_version": _version(result.stdout),
        "sdk_platform_versions": sorted(set(platforms), key=_version_key),
        "build_tools_versions": sorted(set(build_tools), key=_version_key),
        "bundletool_available": "bundletool" in output,
        "diagnostic": output,
    }


def _version_key(value: str) -> tuple[int, ...]:
    match = re.search(r"\d+(?:\.\d+)*", value)
    return tuple(int(part) for part in match.group(0).split(".")) if match else (0,)


def _compatibility_warnings(
    detected: dict, java_version: str | None, build_tools: list[str], platforms: list[str]
) -> None:
    messages = detected["compatibility"]
    agp = _version(detected.get("android_gradle_plugin"))
    gradle = _version(detected["gradle_wrapper"].get("version"))
    if agp and gradle:
        agp_key = _version_key(agp)
        min_gradle = AGP_MIN_GRADLE.get(agp_key[:2])
        if min_gradle and _version_key(gradle) < min_gradle:
            messages.append(
                f"Android Gradle Plugin {agp} requires Gradle "
                f"{'.'.join(map(str, min_gradle))} or later; wrapper is {gradle}."
            )
        elif min_gradle is None:
            messages.append(
                f"No compatibility rule is recorded for Android Gradle Plugin {agp}; verify its Gradle requirement."
            )
    if agp and _version_key(agp) >= (8, 0) and java_version and _version_key(java_version)[0] < 17:
        messages.append(
            f"Android Gradle Plugin {agp} requires JDK 17 or later; detected JDK {java_version}."
        )
    if not java_version:
        messages.append("Configure an existing JDK manually before building; none was detected.")
    if not detected["android_sdk"]["available"]:
        messages.append("Configure ANDROID_HOME or ANDROID_SDK_ROOT with an existing Android SDK.")
    elif not detected["android_sdk"]["sdkmanager_available"]:
        messages.append("Android SDK is present, but sdkmanager/Android CLI was not detected.")
    if not detected["docker_worker"]["docker_available"]:
        messages.append("Docker is unavailable; Android builds require an isolated Docker worker.")
    if not detected["docker_worker"]["image_configured"]:
        messages.append("Set BUILD_WORKER_IMAGE to a pre-provisioned, trusted Android build image.")
    if not build_tools:
        messages.append("No Android SDK build-tools packages were detected.")
    if not platforms:
        messages.append("No Android SDK platforms were detected.")
