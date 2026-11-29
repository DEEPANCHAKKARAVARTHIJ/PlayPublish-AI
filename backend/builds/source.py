"""Exact-SHA Git acquisition into disposable workspaces; repository content is not run here."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from backend.integrations.github import GitHubError
from backend.security.secrets import redact_secrets
from backend.settings import settings


class BuildSourceError(RuntimeError):
    def __init__(self, message: str, category: str = "repository_acquisition"):
        super().__init__(message)
        self.category = category


def acquire_repository(
    owner: str, repository: str, commit_sha: str, token: str | None, should_stop=None
):
    """Return a TemporaryDirectory containing an exact commit checkout and clean Git config."""
    if (
        not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", owner)
        or not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", repository)
        or not re.fullmatch(r"[0-9a-f]{40}", commit_sha)
    ):
        raise BuildSourceError("Repository or commit reference is invalid.")
    workspace = tempfile.TemporaryDirectory(prefix="playpublish-build-")
    root = Path(workspace.name).resolve()
    try:
        if "," in str(root):
            raise BuildSourceError("Temporary workspace path contains a Docker mount delimiter.")
        template = root / ".git-template"
        template.mkdir()
        hooks = template / "hooks"
        hooks.mkdir()
        empty_config = root / ".gitconfig"
        empty_config.write_text("", encoding="utf-8")
        minimal_path = os.environ.get("PATH", "")
        environment = {
            key: os.environ[key]
            for key in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP", "LANG", "LC_ALL")
            if key in os.environ
        }
        environment.update(
            {
                "PATH": minimal_path,
                "HOME": str(root),
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": str(empty_config),
                "GIT_TERMINAL_PROMPT": "0",
                "GIT_LFS_SKIP_SMUDGE": "1",
                "GIT_OPTIONAL_LOCKS": "0",
            }
        )
        if token:
            import base64

            encoded = base64.b64encode(f"x-access-token:{token}".encode()).decode("ascii")
            environment.update(
                {
                    "GIT_CONFIG_COUNT": "1",
                    "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
                    "GIT_CONFIG_VALUE_0": f"Authorization: Basic {encoded}",
                }
            )
        git = shutil.which("git")
        if not git:
            raise BuildSourceError("Git is not installed; install it manually before building.")

        def run(args: list[str], *, timeout: int = 120) -> str:
            try:
                with tempfile.TemporaryFile(mode="w+b") as output_file:
                    process = subprocess.Popen(
                        [git, *args],
                        cwd=root,
                        env=environment,
                        stdin=subprocess.DEVNULL,
                        stdout=output_file,
                        stderr=subprocess.STDOUT,
                    )
                    started = time.monotonic()
                    while process.poll() is None:
                        if should_stop:
                            reason = should_stop()
                            if reason:
                                process.kill()
                                process.wait(timeout=5)
                                raise BuildSourceError(
                                    "Repository acquisition was stopped.", reason
                                )
                        if time.monotonic() - started > timeout:
                            process.kill()
                            process.wait(timeout=5)
                            raise BuildSourceError(
                                "Repository acquisition exceeded its time limit.", "timeout"
                            )
                        time.sleep(0.2)
                    output_file.seek(0)
                    output = output_file.read(64 * 1024).decode("utf-8", errors="replace")
            except OSError as exc:
                raise BuildSourceError("Git could not start.") from exc
            if process.returncode:
                output = redact_secrets(output, limit=3000)
                if re.search(
                    r"authentication failed|repository not found|could not read",
                    output,
                    re.IGNORECASE,
                ):
                    raise BuildSourceError(
                        "GitHub denied repository access; check the configured read-only token."
                    )
                raise BuildSourceError(
                    f"Repository acquisition failed: {output or 'Git returned an error.'}"
                )
            return output

        run(["init", "--quiet", f"--template={template.as_posix()}"])
        run(
            [
                "-c",
                f"core.hooksPath={hooks.as_posix()}",
                "-c",
                "core.autocrlf=false",
                "-c",
                "core.symlinks=true",
                "-c",
                "fetch.fsckObjects=true",
                "-c",
                "transfer.fsckObjects=true",
                "-c",
                "protocol.file.allow=never",
                "-c",
                "protocol.ext.allow=never",
                "remote",
                "add",
                "origin",
                f"https://github.com/{owner}/{repository}.git",
            ]
        )
        run(
            [
                "-c",
                f"core.hooksPath={hooks.as_posix()}",
                "-c",
                "http.followRedirects=false",
                "-c",
                "fetch.fsckObjects=true",
                "fetch",
                "--no-tags",
                "--depth=1",
                "origin",
                commit_sha,
            ],
            timeout=300,
        )
        run(
            [
                "-c",
                f"core.hooksPath={hooks.as_posix()}",
                "-c",
                "core.autocrlf=false",
                "-c",
                "core.symlinks=true",
                "checkout",
                "--force",
                "--detach",
                commit_sha,
            ],
            timeout=120,
        )
        exact_sha = run(["rev-parse", "HEAD"]).strip()
        if exact_sha != commit_sha:
            raise BuildSourceError("Checked out commit does not match the requested SHA.")
        try:
            size = sum(
                item.stat(follow_symlinks=False).st_size
                for item in root.rglob("*")
                if item.is_file() and not item.is_symlink() and ".git" not in item.parts
            )
        except OSError as exc:
            raise BuildSourceError("Could not verify the acquired repository size.") from exc
        if size > settings.max_build_repository_mb * 1024 * 1024:
            raise GitHubError(413, "Repository checkout exceeds the configured build size limit")
        shutil.rmtree(template, ignore_errors=True)
        empty_config.unlink(missing_ok=True)
        return workspace
    except Exception:
        workspace.cleanup()
        raise
