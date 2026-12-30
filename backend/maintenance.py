"""Operator maintenance commands: backup, verification, restore, integrity and cleanup.

    python -m backend.maintenance backup --out backups/
    python -m backend.maintenance verify backups/playpublish-20261206T120000Z.db
    python -m backend.maintenance restore backups/playpublish-....db --to sqlite:///restored.db
    python -m backend.maintenance integrity
    python -m backend.maintenance cleanup            # dry run: reports only
    python -m backend.maintenance cleanup --apply    # removes expired sessions/limits only
    python -m backend.maintenance reset-login-limits

Safety rules:
- Backups never contain secret values from the environment. The database stores only
  hashes of session tokens and references (never values) for signing secrets.
- Restore never overwrites an existing database; it writes to a new target only.
- Cleanup never deletes artifacts, signing material, release evidence, audit records or
  anything tied to an unresolved publishing or browser outcome.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import create_engine, func, inspect, select, text

BACKUP_FORMAT = 1


def _sqlite_path(database_url: str) -> Path:
    if not database_url.startswith("sqlite:///"):
        raise SystemExit(
            "File backups support SQLite. For PostgreSQL use pg_dump/pg_restore as documented in "
            "docs/backup-and-recovery.md."
        )
    return Path(database_url.removeprefix("sqlite:///"))


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _table_counts(connection: sqlite3.Connection) -> dict[str, int]:
    tables = [
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
    ]
    # Table names come from sqlite_master of the file being checked, and are quoted.
    return {
        table: connection.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]  # nosec B608
        for table in tables
    }


def _revision(connection: sqlite3.Connection) -> str | None:
    try:
        row = connection.execute("SELECT version_num FROM alembic_version").fetchone()
    except sqlite3.Error:
        return None
    return row[0] if row else None


def backup(database_url: str, out_dir: Path) -> Path:
    """Consistent online copy through SQLite's backup API (safe while the API runs)."""
    source_path = _sqlite_path(database_url)
    if not source_path.is_file():
        raise SystemExit(f"Database file not found: {source_path}")
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    target = out_dir / f"playpublish-{stamp}.db"
    if target.exists():
        raise SystemExit(f"Refusing to overwrite existing backup {target}")
    source = sqlite3.connect(f"file:{source_path.as_posix()}?mode=ro", uri=True)
    destination = sqlite3.connect(target)
    try:
        source.backup(destination)
        destination.commit()
        # The copy inherits WAL mode from the live database; a backup must be one
        # self-contained file so its checksum covers every committed page.
        destination.execute("PRAGMA journal_mode=DELETE")
        manifest = {
            "format": BACKUP_FORMAT,
            "created_at": datetime.now(UTC).isoformat(),
            "alembic_revision": _revision(destination),
            "table_counts": _table_counts(destination),
            "integrity_check": destination.execute("PRAGMA integrity_check").fetchone()[0],
        }
    finally:
        destination.close()
        source.close()
    manifest["sha256"] = _sha256(target)
    target.with_suffix(".json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return target


def verify(backup_path: Path) -> dict:
    """Checksum, SQLite integrity, schema revision and row counts must match the manifest."""
    manifest_path = backup_path.with_suffix(".json")
    if not backup_path.is_file() or not manifest_path.is_file():
        raise SystemExit("Backup file or its manifest is missing")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    problems = []
    if _sha256(backup_path) != manifest.get("sha256"):
        problems.append("checksum mismatch")
    connection = sqlite3.connect(f"file:{backup_path.as_posix()}?mode=ro", uri=True)
    try:
        integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            problems.append(f"integrity_check: {integrity}")
        if _revision(connection) != manifest.get("alembic_revision"):
            problems.append("schema revision differs from the manifest")
        if _table_counts(connection) != manifest.get("table_counts"):
            problems.append("table row counts differ from the manifest")
    finally:
        connection.close()
    return {"backup": str(backup_path), "valid": not problems, "problems": problems, **manifest}


def restore(backup_path: Path, target_url: str) -> Path:
    """Restore a verified backup into a new database file; never overwrites."""
    result = verify(backup_path)
    if not result["valid"]:
        raise SystemExit(f"Backup failed verification: {result['problems']}")
    target = _sqlite_path(target_url)
    if target.exists():
        raise SystemExit(
            f"Refusing to overwrite existing database {target}; restore to a new path, verify it, "
            "then switch DATABASE_URL while the API is stopped."
        )
    target.parent.mkdir(parents=True, exist_ok=True)
    source = sqlite3.connect(f"file:{backup_path.as_posix()}?mode=ro", uri=True)
    destination = sqlite3.connect(target)
    try:
        source.backup(destination)
        destination.commit()
        if destination.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise SystemExit("Restored database failed its integrity check")
        if _table_counts(destination) != result["table_counts"]:
            raise SystemExit("Restored row counts differ from the backup manifest")
    finally:
        destination.close()
        source.close()
    return target


def integrity(database_url: str) -> dict:
    """Database integrity plus migration state; works for SQLite and PostgreSQL."""
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    root = Path(__file__).resolve().parents[1]
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "alembic"))
    head = ScriptDirectory.from_config(config).get_current_head()
    engine = create_engine(database_url)
    try:
        with engine.connect() as connection:
            if "alembic_version" in inspect(connection).get_table_names():
                current = connection.execute(text("SELECT version_num FROM alembic_version")).scalar()
            else:
                # A pre-migration (Phase 1) database: report it instead of failing.
                current = None
            if engine.dialect.name == "sqlite":
                check = connection.execute(text("PRAGMA integrity_check")).scalar()
                foreign = connection.execute(text("PRAGMA foreign_key_check")).fetchall()
            else:
                check = "ok" if connection.execute(text("SELECT 1")).scalar() == 1 else "failed"
                foreign = []
            tables = len(inspect(connection).get_table_names())
    finally:
        engine.dispose()
    return {
        "dialect": engine.dialect.name,
        "integrity_check": check,
        "foreign_key_violations": len(foreign),
        "migration_current": current,
        "migration_head": head,
        "migration_up_to_date": current == head,
        "tables": tables,
    }


def cleanup(database_url: str, *, apply: bool, job_days: int = 180) -> dict:
    """Expired sessions and rate-limit windows are removed with --apply. Old terminal job
    logs are reported only; nothing tied to artifacts, signing, release evidence, audit
    records or unresolved outcomes is ever deleted automatically."""
    from sqlalchemy.orm import Session

    from backend.database.models import AnalysisJob, AuthRateLimit, AuthSession, BuildJob
    from backend.security.sessions import cleanup_rate_limits, cleanup_sessions

    engine = create_engine(database_url)
    now = datetime.now(UTC)
    cutoff = now - timedelta(days=job_days)
    try:
        with Session(engine) as db:
            report = {
                "expired_sessions": db.scalar(
                    select(func.count()).select_from(AuthSession).where(
                        (AuthSession.absolute_expires_at < now - timedelta(days=1))
                        | (AuthSession.revoked_at < now - timedelta(days=7))
                    )
                ),
                "expired_rate_limit_windows": db.scalar(
                    select(func.count()).select_from(AuthRateLimit).where(
                        AuthRateLimit.window_ends_at <= now
                    )
                ),
                "old_failed_or_cancelled_analysis_jobs": db.scalar(
                    select(func.count()).select_from(AnalysisJob).where(
                        AnalysisJob.status.in_(("failed", "cancelled")), AnalysisJob.created_at < cutoff
                    )
                ),
                "old_failed_or_cancelled_build_jobs": db.scalar(
                    select(func.count()).select_from(BuildJob).where(
                        BuildJob.status.in_(("failed", "cancelled")), BuildJob.created_at < cutoff
                    )
                ),
                "applied": apply,
                "note": "Job rows are reported only; review and archive them manually.",
            }
            if apply:
                report["removed_sessions"] = cleanup_sessions(db, now)
                report["removed_rate_limit_windows"] = cleanup_rate_limits(db, now)
    finally:
        engine.dispose()
    return report


def reset_login_limits(database_url: str) -> int:
    """Recovery for an administrator locked out by a password-guessing attack."""
    from sqlalchemy.orm import Session

    from backend.database.models import AuthRateLimit

    engine = create_engine(database_url)
    try:
        with Session(engine) as db:
            removed = db.query(AuthRateLimit).delete()
            db.commit()
    finally:
        engine.dispose()
    return removed


def main(argv: list[str] | None = None) -> int:
    from backend.settings import settings

    parser = argparse.ArgumentParser(prog="python -m backend.maintenance", description=__doc__.splitlines()[0])
    parser.add_argument("--database-url", default=settings.database_url)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("backup").add_argument("--out", type=Path, default=Path("backups"))
    commands.add_parser("verify").add_argument("backup", type=Path)
    restore_parser = commands.add_parser("restore")
    restore_parser.add_argument("backup", type=Path)
    restore_parser.add_argument("--to", required=True, help="New sqlite:/// URL (must not exist)")
    commands.add_parser("integrity")
    cleanup_parser = commands.add_parser("cleanup")
    cleanup_parser.add_argument("--apply", action="store_true")
    cleanup_parser.add_argument("--job-days", type=int, default=180)
    commands.add_parser("reset-login-limits")
    args = parser.parse_args(argv)
    if args.command == "backup":
        result: object = {"backup": str(backup(args.database_url, args.out))}
    elif args.command == "verify":
        result = verify(args.backup)
    elif args.command == "restore":
        result = {"restored_to": str(restore(args.backup, args.to))}
    elif args.command == "integrity":
        result = integrity(args.database_url)
    elif args.command == "cleanup":
        result = cleanup(args.database_url, apply=args.apply, job_days=args.job_days)
    else:
        result = {"removed_rate_limit_windows": reset_login_limits(args.database_url)}
    print(json.dumps(result, indent=2, default=str))
    if isinstance(result, dict) and result.get("valid") is False:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
