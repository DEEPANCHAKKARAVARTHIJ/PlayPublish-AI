"""Immutable artifact storage and integrity helpers."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import tempfile
from pathlib import Path

from backend.builds.engine import BuildEngineError


def _reject_symlink_components(path: Path) -> None:
    absolute = Path(os.path.abspath(path))
    current = Path(absolute.anchor)
    for component in absolute.parts[1:]:
        current = current / component
        if current.exists() and current.is_symlink():
            raise BuildEngineError(
                "artifact_storage", "Artifact storage path cannot contain symlinks."
            )


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _safe_directory(root: Path, relative: Path) -> Path:
    current = root
    for part in relative.parts:
        current = current / part
        if current.exists() and current.is_symlink():
            raise BuildEngineError("artifact_storage", "Artifact storage contains a symlink.")
        current.mkdir(exist_ok=True)
    resolved = current.resolve()
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise BuildEngineError(
            "artifact_storage", "Artifact path escaped configured storage."
        ) from exc
    return resolved


def _storage_lock(root: Path):
    """Cross-process lock around quota calculation and immutable object creation."""
    import contextlib
    import time

    @contextlib.contextmanager
    def acquire():
        lock_path = root / ".quota.lock"
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if os.fstat(fd).st_size == 0:
                os.write(fd, b"0")
            if os.name == "nt":
                import msvcrt

                while True:
                    try:
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                        break
                    except OSError:
                        time.sleep(0.05)
                try:
                    yield
                finally:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    return acquire()


def store_immutable(
    source: Path,
    *,
    root: Path,
    application_id: str,
    job_id: str,
    max_total_bytes: int,
) -> tuple[str, str, int]:
    """Atomically store bytes under app/job/digest; an existing object is never overwritten."""
    _reject_symlink_components(root)
    root.mkdir(parents=True, exist_ok=True)
    if root.is_symlink():
        raise BuildEngineError("artifact_storage", "Artifact root must not be a symlink.")
    root = root.resolve()
    digest = sha256_file(source)
    size = source.stat().st_size
    with _storage_lock(root):
        used = sum(
            item.stat().st_size
            for item in root.rglob("*")
            if item.is_file() and not item.is_symlink()
        )
        if used + size > max_total_bytes:
            raise BuildEngineError("resource_limit", "Artifact storage quota would be exceeded.")
        folder = _safe_directory(root, Path(application_id) / job_id / digest)
        filename = source.name
        if not re.fullmatch(r"[A-Za-z0-9._ -]{1,180}", filename) or filename in {".", ".."}:
            filename = "artifact.bin"
        destination = folder / filename
        if destination.exists():
            if destination.is_symlink() or sha256_file(destination) != digest:
                raise BuildEngineError(
                    "artifact_storage", "Immutable artifact path already has different content."
                )
            return destination.relative_to(root).as_posix(), digest, size
        fd, temporary_name = tempfile.mkstemp(prefix=".artifact-", dir=folder)
        temporary = Path(temporary_name)
        try:
            with os.fdopen(fd, "wb") as target, source.open("rb") as input_file:
                shutil.copyfileobj(input_file, target, length=1024 * 1024)
                target.flush()
                os.fsync(target.fileno())
            try:
                os.link(temporary, destination)
            except FileExistsError:
                if sha256_file(destination) != digest:
                    raise BuildEngineError(
                        "artifact_storage", "Immutable artifact path collision detected."
                    )
            return destination.relative_to(root).as_posix(), digest, size
        finally:
            temporary.unlink(missing_ok=True)


def verified_path(root: Path, relative_path: str, expected_sha256: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{64}", expected_sha256):
        raise BuildEngineError("artifact_integrity", "Stored artifact checksum is invalid.")
    path = safe_path(root, relative_path)
    if not path.is_file() or sha256_file(path) != expected_sha256:
        raise BuildEngineError(
            "artifact_integrity", "Artifact is missing or failed SHA-256 verification."
        )
    return path


def safe_path(root: Path, relative_path: str) -> Path:
    relative = Path(relative_path)
    # Check the raw segments too: Path() silently drops "." and empty segments, so "" or
    # "." would otherwise resolve to the storage root itself.
    raw_segments = str(relative_path).replace("\\", "/").split("/")
    if (
        relative.is_absolute()
        or not relative.parts
        or any(part in {"", ".", ".."} for part in raw_segments)
        or any(part in {"", ".", ".."} for part in relative.parts)
    ):
        raise BuildEngineError("artifact_storage", "Stored artifact path is invalid.")
    _reject_symlink_components(root)
    root = root.resolve()
    current = root
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            raise BuildEngineError("artifact_storage", "Artifact path contains a symlink.")
    path = current.resolve()
    try:
        path.relative_to(root)
    except ValueError as exc:
        raise BuildEngineError(
            "artifact_storage", "Artifact path escaped configured storage."
        ) from exc
    return path


def belongs_to_build(relative_path: str, application_id: str, job_id: str, digest: str) -> bool:
    relative = Path(relative_path)
    return (
        not relative.is_absolute()
        and len(relative.parts) == 4
        and relative.parts[0] == application_id
        and relative.parts[1] == job_id
        and relative.parts[2] == digest
        and relative.parts[3] not in {"", ".", ".."}
    )


def cleanup_orphaned_files(
    root: Path, referenced_paths: set[str], *, older_than_seconds: int
) -> int:
    """Remove only old regular files not referenced in the database."""
    if not root.exists() or root.is_symlink():
        return 0
    try:
        _reject_symlink_components(root)
    except BuildEngineError:
        return 0
    import time

    removed = 0
    for path in root.rglob("*"):
        if path.is_symlink() or not path.is_file():
            continue
        relative = path.relative_to(root).as_posix()
        if relative == ".quota.lock":
            continue
        partial = path.name.startswith(".artifact-") and path.stat().st_mtime < time.time() - 600
        orphan_cutoff = time.time() - min(older_than_seconds, 3600)
        expired_orphan = relative not in referenced_paths and path.stat().st_mtime < orphan_cutoff
        if partial or expired_orphan:
            path.unlink(missing_ok=True)
            removed += 1
    for directory in sorted(root.rglob("*"), key=lambda item: len(item.parts), reverse=True):
        if directory.is_dir() and not directory.is_symlink():
            try:
                directory.rmdir()
            except OSError:
                pass
    return removed
