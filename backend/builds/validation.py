"""Run trusted Android artifact validators in a separate, source-free container."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

from backend.builds.engine import BuildEngineError, _run_cancellable
from backend.security.secrets import redact_secrets
from backend.settings import settings


def validate_with_trusted_tools(
    path: Path, artifact_type: str, timeout: int = 120, should_stop=None
) -> dict:
    image = settings.build_validator_image
    docker = shutil.which("docker")
    if not image or not docker:
        raise BuildEngineError(
            "artifact_validation",
            "A pinned trusted BUILD_VALIDATOR_IMAGE and Docker are required for full artifact validation.",
        )
    resolved = path.resolve(strict=True)
    if not resolved.is_file() or resolved.is_symlink() or artifact_type not in {"apk", "aab"}:
        raise BuildEngineError("artifact_validation", "Artifact input is invalid.")
    args = [
        docker,
        "run",
        "--rm",
        "--pull=never",
        "--network=none",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--pids-limit=64",
        "--memory=1g",
        "--cpus=1",
        "--user=10001:10001",
        "--tmpfs",
        "/tmp:rw,nosuid,nodev,size=64m,uid=10001,gid=10001",
        "--mount",
        f"type=bind,src={resolved},dst=/input/artifact,readonly",
        "--entrypoint=/usr/local/bin/playpublish-validate",
        image,
        "--type",
        artifact_type,
        "--input",
        "/input/artifact",
        "--max-size-bytes",
        str(settings.max_build_artifact_mb * 1024 * 1024),
    ]
    env = {
        key: os.environ[key]
        for key in ("PATH", "SYSTEMROOT", "WINDIR", "DOCKER_HOST", "DOCKER_CONFIG")
        if key in os.environ
    }
    try:
        result_code, output = _run_cancellable(
            args,
            timeout=timeout,
            env=env,
            should_stop=should_stop or (lambda: None),
        )
    except BuildEngineError:
        raise
    except subprocess.TimeoutExpired as exc:
        raise BuildEngineError("timeout", "Independent artifact validation timed out.") from exc
    except OSError as exc:
        raise BuildEngineError(
            "artifact_validation", "Trusted artifact validator could not start."
        ) from exc
    output = redact_secrets(output, limit=16_000)
    if result_code:
        raise BuildEngineError(
            "artifact_validation", "Trusted Android tooling rejected the artifact."
        )
    try:
        report = json.loads(output)
    except json.JSONDecodeError as exc:
        raise BuildEngineError(
            "artifact_validation", "Trusted validator returned invalid structured output."
        ) from exc
    if not isinstance(report, dict) or report.get("artifact_type") != artifact_type:
        raise BuildEngineError(
            "artifact_validation", "Trusted validator output did not match the artifact type."
        )
    required_strings = ("application_id", "signature_status", "publishing_eligibility")
    if any(key not in report for key in required_strings):
        raise BuildEngineError(
            "artifact_validation", "Trusted validator omitted required artifact evidence."
        )
    if report["signature_status"] not in {"signed", "unsigned", "invalid", "unknown"}:
        raise BuildEngineError(
            "artifact_validation", "Trusted validator returned an invalid signature status."
        )
    if report["signature_status"] == "signed" and not report.get("certificate_sha256"):
        raise BuildEngineError(
            "artifact_validation", "Signed artifact certificate fingerprint could not be verified."
        )
    if report["publishing_eligibility"] not in {"ineligible", "unknown", "requires_review"}:
        raise BuildEngineError(
            "artifact_validation", "Validator may not declare an artifact production-ready."
        )
    fingerprint = report.get("certificate_sha256")
    if fingerprint is not None and not re.fullmatch(r"(?i)(?:[0-9a-f]{2}:?){32}", fingerprint):
        raise BuildEngineError(
            "artifact_validation", "Trusted validator returned an invalid certificate fingerprint."
        )
    report["artifact_size_bytes"] = resolved.stat().st_size
    digest = hashlib.sha256()
    with resolved.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    report["sha256"] = digest.hexdigest()
    report["structural_validation"] = "passed"
    return report
