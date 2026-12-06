"""Resource-limited Android builds in user-configured Docker worker images."""

from __future__ import annotations

import hashlib
import json
import os
import queue
import re
import shlex
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
import zipfile
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from uuid import uuid4

from backend.security.secrets import contains_secret_material, redact_secrets
from backend.settings import settings


class BuildEngineError(RuntimeError):
    def __init__(self, category: str, message: str):
        super().__init__(message)
        self.category = category


def gradle_task(module_path: str, variant: str, artifact_type: str) -> str:
    if not re.fullmatch(r":(?:[A-Za-z0-9_-]+(?::[A-Za-z0-9_-]+)*)?", module_path):
        raise BuildEngineError("invalid_request", "Invalid Android application module path.")
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9]*", variant):
        raise BuildEngineError("invalid_request", "Invalid Android build variant.")
    if artifact_type not in {"apk", "aab"}:
        raise BuildEngineError("invalid_request", "Unsupported Android artifact type.")
    if artifact_type == "aab" and not variant.endswith("Release"):
        raise BuildEngineError("invalid_request", "Android App Bundles require a Release variant.")
    task_type = "bundle" if artifact_type == "aab" else "assemble"
    task = f"{task_type}{variant[0].upper() + variant[1:]}"
    return f"{module_path}{':' if module_path != ':' else ''}{task}"


def _docker_environment() -> dict[str, str]:
    env = {"PATH": os.environ.get("PATH", "")}
    for key in (
        "SYSTEMROOT",
        "WINDIR",
        "TEMP",
        "TMP",
        "DOCKER_HOST",
        "DOCKER_CONTEXT",
        "DOCKER_CONFIG",
    ):
        if os.environ.get(key):
            env[key] = os.environ[key]
    return env


def _docker(*args: str, timeout: float = 30) -> str:
    docker = shutil.which("docker")
    if not docker:
        raise BuildEngineError("environment", "Docker is unavailable on this build host.")
    try:
        result = subprocess.run(
            [docker, *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout,
            check=False,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=_docker_environment(),
        )
    except subprocess.TimeoutExpired as exc:
        raise BuildEngineError("timeout", "Docker worker command timed out.") from exc
    except OSError as exc:
        raise BuildEngineError(
            "environment", "Docker could not start the isolated build worker."
        ) from exc
    output = redact_secrets(result.stdout, limit=4000)
    if result.returncode:
        raise BuildEngineError("environment", output or "Docker worker operation failed.")
    return output


def _run_cancellable(
    command: list[str],
    *,
    timeout: float,
    env: dict[str, str],
    should_stop: Callable[[], str | None],
) -> tuple[int, str]:
    """Run a trusted host utility with bounded output and cooperative cancellation."""
    try:
        process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
        )
    except OSError as exc:
        raise BuildEngineError("environment", "A trusted build utility could not start.") from exc
    output: list[str] = []
    total = 0

    def drain() -> None:
        nonlocal total
        assert process.stdout is not None
        for line in process.stdout:
            output.append(line)
            total += len(line)
            while output and total > 32_000:
                total -= len(output.pop(0))

    reader = threading.Thread(target=drain, name="playpublish-tool-output", daemon=True)
    reader.start()
    started = time.monotonic()
    reason = None
    while process.poll() is None:
        reason = should_stop()
        if reason or time.monotonic() - started > timeout:
            process.kill()
            process.wait(timeout=5)
            reader.join(timeout=5)
            if reason:
                raise BuildEngineError(
                    reason, "Build was stopped during trusted artifact processing."
                )
            raise BuildEngineError("timeout", "Trusted artifact processing timed out.")
        time.sleep(0.1)
    reader.join(timeout=5)
    return process.returncode or 0, "".join(output)


def _image_environment_flags(image: str) -> list[str]:
    raw = _docker(
        "image",
        "inspect",
        "--format",
        '{{range .Config.Env}}{{println (index (split . "=") 0)}}{{end}}',
        image,
    )
    keep = {
        "PATH",
        "HOME",
        "GRADLE_USER_HOME",
        "ANDROID_USER_HOME",
        "ANDROID_SDK_HOME",
        "JAVA_HOME",
        "ANDROID_HOME",
        "ANDROID_SDK_ROOT",
        "ANDROID_NDK_HOME",
        "LANG",
        "LC_ALL",
        "TZ",
    }
    keys = {
        item.strip()
        for item in raw.splitlines()
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", item.strip()) and item.strip() not in keep
    }
    return [f"--env={key}=" for key in sorted(keys)]


def _worker_container_environment_flags(image: str) -> list[str]:
    """Sanitize inherited image variables first, then set trusted worker paths last."""
    return [
        *_image_environment_flags(image),
        "--env=HOME=/home/build",
        "--env=GRADLE_USER_HOME=/gradle-cache",
        "--env=ANDROID_USER_HOME=/home/build/.android",
        "--env=ANDROID_SDK_HOME=/home/build",
    ]


def _proxy_setup(proxy: str | None) -> str:
    """Shell that routes the warm-up pass (wrapper download and dependency resolution)
    through the allow-listing egress proxy. Only a validated host and port are used."""
    if not proxy:
        return ""
    match = re.fullmatch(r"http://([a-z0-9][a-z0-9.-]{0,120}):([0-9]{2,5})", proxy)
    if not match:
        raise BuildEngineError("environment", "BUILD_WORKER_PROXY is not a valid http://host:port.")
    host, port = match.groups()
    properties = "\\n".join(
        f"systemProp.{scheme}.{key}={value}"
        for scheme in ("http", "https")
        for key, value in (("proxyHost", host), ("proxyPort", port))
    )
    return (
        f"printf '{properties}\\n' > \"$GRADLE_USER_HOME/gradle.properties\"; "
        f"export JAVA_OPTS='-Dhttp.proxyHost={host} -Dhttp.proxyPort={port} "
        f"-Dhttps.proxyHost={host} -Dhttps.proxyPort={port}'; "
    )


def _gradle_worker_script(
    task: str, network: str, finished_marker: str, proxy: str | None = None
) -> str:
    """Run an optional restricted-network cache warmup followed by an offline build."""
    gradle = "/bin/sh ./gradlew --no-daemon --console=plain --max-workers=2"
    prewarm = (
        f"{_proxy_setup(proxy)}{gradle} {task}; unset JAVA_OPTS; " if network != "none" else ""
    )
    return (
        f"set -eu; tar -xf - -C /workspace; cd /workspace; "
        f"{prewarm}"
        f"{gradle} --offline --rerun-tasks {task}; "
        f"printf '\\n{finished_marker}\\n'; sleep 600"
    )


def stop_orphaned_builds(job_id: str) -> None:
    docker = shutil.which("docker")
    if not docker or not re.fullmatch(r"[0-9a-fA-F-]{36}", job_id):
        return
    result = subprocess.run(
        [docker, "ps", "-aq", "--filter", f"label=playpublish.job={job_id}"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=10,
        check=False,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_docker_environment(),
    )
    for container in result.stdout.splitlines()[:4]:
        if re.fullmatch(r"[0-9a-fA-F]{12,64}", container.strip()):
            subprocess.run(
                [docker, "rm", "--force", container.strip()],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
                check=False,
                env=_docker_environment(),
            )


def _safe_tar(
    proc: subprocess.Popen,
    root: Path,
    max_bytes: int,
    should_stop: Callable[[], str | None] | None = None,
) -> None:
    total = 0
    file_count = 0
    with tarfile.open(fileobj=proc.stdin, mode="w|") as archive:
        for path in sorted(root.rglob("*")):
            if should_stop:
                reason = should_stop()
                if reason:
                    raise BuildEngineError(reason, "Build stopped while streaming source files.")
            if ".git-template" in path.parts or path.name == ".gitconfig":
                continue
            relative = path.relative_to(root).as_posix()
            name = path.name.casefold()
            components = {part.casefold() for part in PurePosixPath(relative).parts}
            if (
                path.suffix.casefold()
                in {
                    ".jks",
                    ".keystore",
                    ".p12",
                    ".pfx",
                    ".pem",
                    ".key",
                    ".mobileprovision",
                    ".asc",
                    ".gpg",
                    ".der",
                    ".crt",
                    ".cer",
                }
                or name
                in {
                    "keystore.properties",
                    "signing.properties",
                    "credentials.properties",
                    "local.properties",
                    "id_rsa",
                    "id_ed25519",
                }
                or name == ".env"
                or name.startswith(".env.")
                or name.startswith("service-account")
                and name.endswith(".json")
                or name.startswith("google-services")
                and name.endswith(".json")
                or ".ssh" in components
                or "credentials" in components
                or "secrets" in components
            ):
                continue
            if path.is_symlink():
                continue
            if len(components) > 0 and components.intersection({".git", ".git-template"}):
                continue
            if relative == ".git" or relative.startswith(".git/"):
                # Gradle builds use the source tree, not the host Git object database/config.
                continue
            pure = PurePosixPath(relative)
            if pure.is_absolute() or any(part in ("", ".", "..") for part in pure.parts):
                continue
            info = path.stat()
            file_count += 1
            if file_count > 100_000:
                raise BuildEngineError(
                    "resource_limit", "Repository source exceeds the build file-count limit."
                )
            if path.is_dir():
                item = tarfile.TarInfo(relative + "/")
                item.type = tarfile.DIRTYPE
                item.mode = 0o755
                archive.addfile(item)
                continue
            if not path.is_file():
                continue
            total += info.st_size
            if total > max_bytes:
                raise BuildEngineError(
                    "resource_limit", "Repository source exceeds the build workspace limit."
                )
            if (
                path.suffix.casefold()
                in {
                    ".gradle",
                    ".kts",
                    ".properties",
                    ".xml",
                    ".toml",
                    ".json",
                    ".yaml",
                    ".yml",
                    ".kt",
                    ".java",
                    ".sh",
                    ".py",
                    ".txt",
                    ".conf",
                }
                and info.st_size <= 2 * 1024 * 1024
            ):
                content = path.read_bytes()
                if b"\0" not in content and contains_secret_material(
                    content.decode("utf-8", errors="replace")
                ):
                    raise BuildEngineError(
                        "source_secret",
                        "Repository source contains embedded credential-like values and was not sent to the build worker.",
                    )
            item = tarfile.TarInfo(relative)
            item.size = info.st_size
            item.mode = 0o755 if info.st_mode & 0o111 else 0o644
            with path.open("rb") as source:

                class StopCheckingReader:
                    def read(self, size: int = -1) -> bytes:
                        if should_stop:
                            reason = should_stop()
                            if reason:
                                raise BuildEngineError(
                                    reason, "Build stopped while streaming source files."
                                )
                        return source.read(min(size, 1024 * 1024) if size >= 0 else size)

                archive.addfile(item, StopCheckingReader())
    proc.stdin.close()


def _artifact_output_paths(root: Path, module_path: str, artifact_type: str) -> list[str]:
    module = module_path.strip(":").replace(":", "/")
    output_dir = (
        root / module / "build" / "outputs" / ("bundle" if artifact_type == "aab" else "apk")
    ).resolve()
    output_dir.relative_to(root.resolve())
    if not output_dir.is_dir():
        return []
    candidates = []
    for candidate in output_dir.rglob(f"*.{artifact_type}"):
        if candidate.is_symlink() or not candidate.is_file():
            continue
        try:
            candidate.resolve().relative_to(root.resolve())
        except ValueError:
            continue
        if candidate.stat().st_size <= settings.max_build_artifact_mb * 1024 * 1024:
            candidates.append(candidate.relative_to(root).as_posix())
    return sorted(candidates)


def _verify_selected_variant(output_root: Path, artifact: Path, variant: str) -> None:
    """Bind each artifact to Gradle's generated variant/output metadata."""
    for metadata_path in output_root.rglob("output-metadata.json"):
        if metadata_path.is_symlink() or not metadata_path.is_file():
            continue
        if metadata_path.stat().st_size > 1024 * 1024:
            continue
        try:
            metadata_path.resolve().relative_to(output_root.resolve())
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, json.JSONDecodeError):
            continue
        if not isinstance(metadata, dict) or str(metadata.get("variantName", "")).casefold() != variant.casefold():
            continue
        outputs = metadata.get("elements", [])
        if isinstance(outputs, list) and any(
            isinstance(item, dict)
            and Path(str(item.get("outputFile", ""))).name == artifact.name
            for item in outputs
        ):
            return
    raise BuildEngineError(
        "artifact_validation", "Artifact could not be bound to the selected Gradle build variant."
    )


def _match_analysis_metadata(
    validation: dict, expected: dict | None, *, require_all: bool = False
) -> None:
    """Require artifact identity/version to agree with the exact-commit analysis."""
    expected = expected or {}
    fields = ("application_id", "version_code", "version_name")
    for field in fields:
        value = expected.get(field)
        if value in (None, "", "unknown"):
            if require_all:
                raise BuildEngineError(
                    "artifact_validation",
                    f"Production signing blocked because analyzed {field.replace('_', ' ')} is unknown.",
                )
            continue
        if str(validation.get(field, "")).strip().casefold() != str(value).strip().casefold():
            raise BuildEngineError(
                "artifact_validation",
                f"Artifact {field.replace('_', ' ')} does not match the exact-commit analysis.",
            )


def validate_artifact(
    path: Path, artifact_type: str, signed: bool, bundletool_validation: str = "not_applicable"
) -> dict:
    if artifact_type not in {"apk", "aab"}:
        raise BuildEngineError("artifact_validation", "Unknown artifact format.")
    try:
        with zipfile.ZipFile(path) as archive:
            entries = archive.infolist()
            if len(entries) > 100_000 or sum(item.file_size for item in entries) > 8 * 1024**3:
                raise BuildEngineError("resource_limit", "Artifact ZIP exceeds validation limits.")
            names = {item.filename for item in entries}
            required = (
                ("BundleConfig.pb", "base/manifest/AndroidManifest.xml")
                if artifact_type == "aab"
                else ("AndroidManifest.xml",)
            )
            if not all(name in names for name in required):
                label = "AAB" if artifact_type == "aab" else "APK"
                raise BuildEngineError(
                    "artifact_validation", f"{label} is missing required Android metadata."
                )
            for name in required:
                member = archive.getinfo(name)
                if member.file_size > 10 * 1024 * 1024:
                    raise BuildEngineError(
                        "resource_limit", "Android manifest metadata exceeds validation limits."
                    )
                archive.read(name)
    except (OSError, zipfile.BadZipFile) as exc:
        raise BuildEngineError(
            "artifact_validation", "Build output is not a valid Android ZIP artifact."
        ) from exc
    if artifact_type == "aab":
        structural = "Android App Bundle metadata and checksums verified"
    else:
        structural = "APK manifest metadata and checksum verified"
    return {
        "status": "passed_with_limitations"
        if artifact_type == "aab" and bundletool_validation != "passed"
        else "passed",
        "checks": [structural, "artifact size and SHA-256 recorded"],
        "signature": "signed" if signed else "unsigned",
        "bundletool_validation": bundletool_validation,
    }


def _validate_aab_in_worker(docker: str, container: str, remote_path: str) -> str:
    command = (
        "if command -v bundletool >/dev/null 2>&1; then "
        f"bundletool validate --bundle={shlex.quote(remote_path)}; "
        "else echo __PLAYPUBLISH_BUNDLETOOL_UNAVAILABLE__; exit 127; fi"
    )
    try:
        result = subprocess.run(
            [docker, "exec", container, "/bin/sh", "-c", command],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=60,
            check=False,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=_docker_environment(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BuildEngineError(
            "artifact_validation", "Bundletool validation timed out or could not start."
        ) from exc
    output = redact_secrets(result.stdout, limit=4000)
    if result.returncode == 0:
        return "passed"
    if result.returncode == 127 and "__PLAYPUBLISH_BUNDLETOOL_UNAVAILABLE__" in output:
        return "not_available"
    raise BuildEngineError("artifact_validation", "Bundletool rejected the Android App Bundle.")


def _sign_artifact(
    path: Path, artifact_type: str, profile: dict, should_stop: Callable[[], str | None]
) -> None:
    from backend.builds.signing import sign_artifact

    sign_artifact(path, artifact_type, profile, should_stop)


def run_isolated_build(
    *,
    workspace: Path,
    application_id: str,
    job_id: str,
    commit_sha: str,
    module_path: str,
    variant: str,
    artifact_type: str,
    expected_metadata: dict | None,
    sign_release: bool,
    signing_profile: dict | None,
    on_line: Callable[[str], None],
    should_stop: Callable[[], str | None],
) -> list[dict]:
    image = settings.build_worker_image
    if not image:
        raise BuildEngineError(
            "environment",
            "Set BUILD_WORKER_IMAGE to a trusted, pre-provisioned Android build image.",
        )
    if shutil.which("docker") is None:
        raise BuildEngineError("environment", "Docker is unavailable on this build host.")
    task = gradle_task(module_path, variant, artifact_type)
    network = settings.build_worker_network.removeprefix("restricted:")
    if network == "bridge":
        raise BuildEngineError(
            "environment", "Unrestricted Docker bridge networking is not an approved build network."
        )
    cache_key = hashlib.sha256(f"{application_id}:{commit_sha}:{image}".encode()).hexdigest()[:32]
    volume = "playpublish-gradle-" + cache_key
    _docker("volume", "create", volume)
    # Initialize only the Gradle cache volume. It receives no repository, credentials, or host paths.
    _docker(
        "run",
        "--rm",
        "--pull=never",
        "--network=none",
        "--read-only",
        "--user=0:0",
        "--entrypoint=/bin/sh",
        "--mount",
        f"type=volume,source={volume},target=/gradle-cache",
        image,
        "-c",
        "chown 10001:10001 /gradle-cache && chmod 700 /gradle-cache",
    )
    container = "playpublish-build-" + uuid4().hex
    workspace = workspace.resolve()
    root_tmp = tempfile.TemporaryDirectory(prefix="playpublish-output-")
    output_root = Path(root_tmp.name)
    module = module_path.strip(":").replace(":", "/")
    output_kind = "bundle" if artifact_type == "aab" else "apk"
    output_directory = f"/workspace/{module + '/' if module else ''}build/outputs/{output_kind}"
    finished_marker = f"__PLAYPUBLISH_BUILD_FINISHED_{uuid4().hex}__"
    worker_script = _gradle_worker_script(
        task, network, finished_marker, settings.build_worker_proxy if network != "none" else None
    )
    create_args = [
        "create",
        "--pull=never",
        "--name",
        container,
        "--label",
        f"playpublish.job={job_id}",
        "--init",
        f"--network={network}",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--pids-limit=256",
        f"--memory={settings.build_worker_memory_mb}m",
        f"--cpus={settings.build_worker_cpus}",
        "--user=10001:10001",
        "--workdir=/workspace",
        "--tmpfs",
        f"/workspace:rw,exec,nosuid,nodev,size={settings.max_build_repository_mb * 2}m,uid=10001,gid=10001",
        "--tmpfs",
        "/home/build:rw,nosuid,nodev,size=256m,uid=10001,gid=10001,mode=700",
        "--tmpfs",
        "/tmp:rw,nosuid,nodev,size=512m,uid=10001,gid=10001,mode=1777",  # nosec B108
        "--mount",
        f"type=volume,source={volume},target=/gradle-cache",
        *_worker_container_environment_flags(image),
        "--entrypoint=/bin/sh",
        image,
        "-c",
        worker_script,
    ]
    proc: subprocess.Popen | None = None
    stored_paths: list[Path] = []
    completed = False
    try:
        _docker(*create_args)
        docker = shutil.which("docker")
        proc = subprocess.Popen(
            [docker, "start", "--attach", "--interactive", container],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=_docker_environment(),
            bufsize=0,
        )
        lines: queue.Queue[str | None] = queue.Queue(maxsize=1000)

        def reader() -> None:
            try:
                for raw in iter(proc.stdout.readline, b""):
                    lines.put(raw.decode("utf-8", errors="replace"))
            finally:
                lines.put(None)

        reader_thread = threading.Thread(target=reader, daemon=True)
        reader_thread.start()
        tar_error: list[Exception] = []
        log_tail: list[str] = []

        def persist_line(raw: str) -> None:
            safe = redact_secrets(raw, limit=4000)
            log_tail.append(safe)
            del log_tail[:-50]
            on_line(safe)

        def write_source() -> None:
            try:
                _safe_tar(
                    proc,
                    workspace,
                    settings.max_build_repository_mb * 1024 * 1024,
                    should_stop,
                )
            except (OSError, tarfile.TarError, BuildEngineError, ValueError) as exc:
                tar_error.append(exc)
                try:
                    proc.stdin.close()
                except OSError:
                    pass

        tar_thread = threading.Thread(
            target=write_source, name=f"build-source-{container}", daemon=True
        )
        tar_thread.start()
        stopped_reason = None
        build_ready = False
        last_cache_check = 0.0
        while proc.poll() is None:
            while True:
                try:
                    line = lines.get_nowait()
                except queue.Empty:
                    break
                if line is not None:
                    persist_line(line.rstrip())
                    if finished_marker in line:
                        build_ready = True
                        break
            if build_ready:
                break
            if tar_error:
                stopped_reason = getattr(tar_error[0], "category", "resource_limit")
            if not stopped_reason:
                stopped_reason = should_stop()
            if not stopped_reason and time.monotonic() - last_cache_check >= 10:
                last_cache_check = time.monotonic()
                usage = subprocess.run(
                    [docker, "exec", container, "du", "-sk", "/gradle-cache"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    timeout=10,
                    check=False,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    env=_docker_environment(),
                )
                try:
                    cache_kb = int(usage.stdout.split()[0]) if usage.returncode == 0 else 0
                except (IndexError, ValueError):
                    cache_kb = 0
                if cache_kb > settings.max_build_cache_mb * 1024:
                    stopped_reason = "resource_limit"
            if stopped_reason:
                subprocess.run(
                    [docker, "kill", container],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=15,
                    check=False,
                    env=_docker_environment(),
                )
                break
            time.sleep(0.5)
        tar_thread.join(timeout=10)
        if stopped_reason == "cancelled":
            raise BuildEngineError("cancelled", "Build was cancelled.")
        if stopped_reason == "timeout":
            raise BuildEngineError("timeout", "Build exceeded its execution deadline.")
        if stopped_reason == "resource_limit":
            raise BuildEngineError(
                "resource_limit", "Gradle dependency cache exceeded its configured size limit."
            )
        if tar_error:
            raise tar_error[0]
        if not build_ready:
            proc.wait(timeout=20)
            reader_thread.join(timeout=5)
            category = classify_build_error(" ".join(log_tail[-30:]))
            raise BuildEngineError(category, build_error_message(category))
        size_check = subprocess.run(
            [
                docker,
                "exec",
                container,
                "/bin/sh",
                "-c",
                f"du -sb -- {shlex.quote(output_directory)}",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=15,
            check=False,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=_docker_environment(),
        )
        try:
            output_bytes = int(size_check.stdout.split()[0]) if size_check.returncode == 0 else -1
        except (IndexError, ValueError):
            output_bytes = -1
        output_limit = settings.max_build_artifact_mb * 1024 * 1024
        if output_bytes < 0 or output_bytes > output_limit:
            raise BuildEngineError(
                "resource_limit", "Build output exceeded its pre-copy size limit."
            )
        stopped_reason = should_stop()
        if stopped_reason:
            raise BuildEngineError(stopped_reason, "Build stopped before artifact copying.")
        copied_code, _ = _run_cancellable(
            [docker, "cp", f"{container}:{output_directory}", str(output_root / "outputs")],
            timeout=60,
            env=_docker_environment(),
            should_stop=should_stop,
        )
        if copied_code:
            raise BuildEngineError(
                "artifact_missing", "Build completed, but no artifact output directory was found."
            )
        copied_root = output_root / "outputs"
        if copied_root.is_symlink() or not copied_root.is_dir():
            raise BuildEngineError("artifact_validation", "Copied output directory is invalid.")
        # The untrusted container keeps running between the size check and the copy, so the
        # copied tree is measured again: anything written in between cannot slip through.
        copied_bytes = sum(
            item.lstat().st_size for item in copied_root.rglob("*") if item.is_file()
        )
        if copied_bytes > output_limit:
            shutil.rmtree(copied_root, ignore_errors=True)
            raise BuildEngineError(
                "resource_limit", "Build output exceeded its size limit after copying."
            )
        candidates = [
            p for p in copied_root.rglob(f"*.{artifact_type}") if p.is_file() and not p.is_symlink()
        ]
        for candidate in candidates:
            try:
                candidate.resolve().relative_to(copied_root.resolve())
            except ValueError as exc:
                raise BuildEngineError(
                    "artifact_validation", "Artifact output escaped the copied workspace."
                ) from exc
        if not candidates:
            raise BuildEngineError(
                "artifact_missing", f"Gradle completed without a {artifact_type.upper()} artifact."
            )
        stored = []
        storage_root = Path(settings.build_artifact_dir).expanduser().resolve()
        artifact_root = storage_root / application_id
        artifact_root.mkdir(parents=True, exist_ok=True)
        if artifact_root.is_symlink():
            raise BuildEngineError("artifact_storage", "Artifact directory must not be a symlink.")
        artifact_root = artifact_root.resolve()
        try:
            artifact_root.relative_to(storage_root)
        except ValueError as exc:
            raise BuildEngineError(
                "artifact_storage", "Artifact directory escaped configured storage."
            ) from exc
        for artifact in candidates:
            stopped_reason = should_stop()
            if stopped_reason:
                raise BuildEngineError(stopped_reason, "Build stopped before artifact validation.")
            if artifact.stat().st_size > settings.max_build_artifact_mb * 1024 * 1024:
                raise BuildEngineError(
                    "resource_limit", "Build artifact exceeds the configured size limit."
                )
            from backend.builds.artifacts import store_immutable
            from backend.builds.validation import validate_with_trusted_tools

            _verify_selected_variant(copied_root, artifact, variant)
            # Inspect the unsigned output before any release signing key is opened.
            pre_sign_validation = validate_with_trusted_tools(
                artifact,
                artifact_type,
                should_stop=should_stop,
                expected_variant=variant,
            )
            _match_analysis_metadata(
                pre_sign_validation,
                expected_metadata,
                require_all=bool(sign_release and signing_profile and not signing_profile.get("test_only")),
            )
            if sign_release:
                if not signing_profile:
                    raise BuildEngineError("signing", "An application signing profile is required.")
                if not signing_profile.get("test_only"):
                    expected_certificate = signing_profile.get("expected_upload_certificate_sha256")
                    if (
                        not signing_profile.get("production_approved_at")
                        or not expected_certificate
                    ):
                        raise BuildEngineError(
                            "signing",
                            "Production signing approval or expected certificate is unavailable.",
                        )
                    if (
                        expected_certificate.replace(":", "").lower()
                        != str(signing_profile.get("certificate_sha256", ""))
                        .replace(":", "")
                        .lower()
                    ):
                        raise BuildEngineError(
                            "signing",
                            "Production signing profile certificate no longer matches approval.",
                        )
                stopped_reason = should_stop()
                if stopped_reason:
                    raise BuildEngineError(stopped_reason, "Build stopped before signing.")
                _sign_artifact(artifact, artifact_type, signing_profile, should_stop)
            structural = validate_artifact(artifact, artifact_type, False)
            validation = (
                validate_with_trusted_tools(
                    artifact,
                    artifact_type,
                    should_stop=should_stop,
                    expected_variant=variant,
                )
                if sign_release
                else pre_sign_validation
            )
            if sign_release and validation.get("signature_status") != "signed":
                raise BuildEngineError(
                    "artifact_validation",
                    "Final artifact is not signed with the selected signing profile.",
                )
            expected = validation.get("expected_certificate_sha256")
            actual = validation.get("certificate_sha256")
            expected = expected or (signing_profile or {}).get("certificate_sha256")
            if (
                expected
                and actual
                and expected.replace(":", "").lower() != actual.replace(":", "").lower()
            ):
                raise BuildEngineError(
                    "artifact_validation",
                    "Final artifact certificate does not match the approved profile.",
                )
            validation["structural_checks"] = structural["checks"]
            if signing_profile and signing_profile.get("test_only"):
                validation["publishing_eligibility"] = "ineligible"
                validation["signing_profile"] = "test_only"
            elif not sign_release:
                validation["publishing_eligibility"] = "ineligible"
                validation["signing_profile"] = "not_requested"
            stopped_reason = should_stop()
            if stopped_reason:
                raise BuildEngineError(stopped_reason, "Build stopped before artifact storage.")
            relative, digest, size = store_immutable(
                artifact,
                root=storage_root,
                application_id=application_id,
                job_id=job_id,
                max_total_bytes=settings.max_artifact_storage_mb * 1024 * 1024,
            )
            stored.append(
                {
                    "path": relative,
                    "artifact_type": artifact_type,
                    "sha256": digest,
                    "size_bytes": size,
                    "signed": validation.get("signature_status") == "signed",
                    "validation": validation,
                }
            )
            stored_paths.append(storage_root / relative)
        subprocess.run(
            [docker, "kill", container],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=15,
            check=False,
            env=_docker_environment(),
        )
        proc.wait(timeout=20)
        reader_thread.join(timeout=5)
        completed = True
        return stored
    finally:
        subprocess.run(
            [shutil.which("docker") or "docker", "rm", "--force", container],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=15,
            check=False,
            env=_docker_environment(),
        )
        if proc and proc.poll() is None:
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
        if not completed:
            for stored_path in stored_paths:
                stored_path.unlink(missing_ok=True)
        root_tmp.cleanup()


def classify_build_error(output: str) -> str:
    lower = output.casefold()
    if "sdk location not found" in lower or "failed to find target" in lower:
        return "sdk_missing"
    if "license" in lower and ("not accepted" in lower or "accept" in lower):
        return "sdk_license"
    if "could not resolve" in lower or "could not find" in lower or "unknownhostexception" in lower:
        return "dependency_resolution"
    if (
        "outofmemoryerror" in lower
        or "java heap space" in lower
        or "cannot allocate memory" in lower
    ):
        return "resource_limit"
    if "no space left on device" in lower or "disk quota exceeded" in lower:
        return "resource_limit"
    if "requires java" in lower or "unsupported class file major version" in lower:
        return "toolchain_incompatible"
    if "failed to apply plugin" in lower or "could not compile" in lower:
        return "gradle_configuration"
    return "gradle_build"


def build_error_message(category: str) -> str:
    return {
        "sdk_missing": "Required Android SDK platform or build tools are not installed in the configured worker image.",
        "sdk_license": "A required SDK license is not accepted; review and accept it manually before retrying.",
        "dependency_resolution": "Gradle could not resolve a dependency; check the explicitly configured build network or dependency cache.",
        "resource_limit": "The build exceeded worker memory, CPU, process, or artifact size limits.",
        "toolchain_incompatible": "The JDK, Gradle wrapper, Android Gradle Plugin, or Kotlin versions are incompatible.",
        "gradle_configuration": "Gradle configuration failed; inspect the redacted build log.",
        "gradle_build": "Gradle build failed; inspect the redacted build log.",
    }.get(category, "Android build failed; inspect the redacted build log.")
