"""The Android package identity of an application, established by verified analysis.

Package checks used to pass whenever ``Application.package_name`` was empty, and nothing
ever filled it in. Now the package is recorded from the first verified analysis, never
changed afterwards, and every guard treats an unknown package as a mismatch.
"""

from __future__ import annotations

import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.database.models import AnalysisReport, Application

PACKAGE_PATTERN = re.compile(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+")


def verified_package(summary: dict | None) -> str | None:
    item = ((summary or {}).get("summary") or {}).get("application_id")
    if not isinstance(item, dict) or item.get("verification_status") not in {
        "verified",
        "user_confirmed",
    }:
        return None
    value = item.get("value")
    return value if isinstance(value, str) and PACKAGE_PATTERN.fullmatch(value) else None


def record_package_identity(db: Session, application: Application, summary: dict | None) -> None:
    """Record the package once. A package already bound to another real application is
    never copied (two workspaces must not control the same Play package)."""
    if application.package_name:
        return
    package = verified_package(summary)
    if package is None or (summary or {}).get("simulated") and not application.simulated:
        return
    if not application.simulated:
        owner = db.scalar(
            select(Application.id).where(
                Application.package_name == package,
                Application.id != application.id,
                Application.simulated.is_(False),
            )
        )
        if owner:
            return
    application.package_name = package


def application_package(db: Session, application: Application) -> str | None:
    """The bound package, establishing it from the newest verified analysis if needed."""
    if application.package_name:
        return application.package_name
    for report in db.scalars(
        select(AnalysisReport)
        .where(AnalysisReport.application_id == application.id)
        .order_by(AnalysisReport.created_at.desc())
        .limit(10)
    ):
        record_package_identity(db, application, report.summary)
        if application.package_name:
            db.flush()
            return application.package_name
    return None


def require_package(db: Session, application: Application, candidate: str | None) -> str:
    """Raise unless ``candidate`` is exactly the application's established package."""
    from fastapi import HTTPException

    expected = application_package(db, application)
    if not expected:
        raise HTTPException(
            status_code=409,
            detail="The application package is not established yet; run a verified analysis first",
        )
    if candidate != expected:
        raise HTTPException(
            status_code=409,
            detail="Selected package does not match the Android application workspace",
        )
    return expected
