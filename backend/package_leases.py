"""Package-wide Play mutation lease shared by Publishing API and browser workflows.

Every acquisition is a single conditional UPDATE (or a primary-key INSERT), so two
writers can never both observe ``released`` and both take ownership. A blocked
lease is never released implicitly: only an explicit, evidence-bound developer
reconciliation may change it.
"""

from __future__ import annotations

from sqlalchemy import and_, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.database.models import BrowserActionAttempt, PlayConsolePackageLease, utc_now

MUTATING_BROWSER_ACTIONS = frozenset({"fill_text", "select_option", "upload_artifact"})


def current_lease(db: Session, package_name: str) -> PlayConsolePackageLease | None:
    return db.execute(
        select(PlayConsolePackageLease)
        .where(PlayConsolePackageLease.package_name == package_name)
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()


def acquire_package_lease(
    db: Session,
    package_name: str,
    owner_kind: str,
    owner_id: str,
    identity_hash: str | None,
) -> bool:
    """Atomically take (or re-confirm) the package lease. Does not commit."""
    now = utc_now()
    changed = db.execute(
        update(PlayConsolePackageLease)
        .where(
            PlayConsolePackageLease.package_name == package_name,
            or_(
                PlayConsolePackageLease.state == "released",
                and_(
                    PlayConsolePackageLease.owner_kind == owner_kind,
                    PlayConsolePackageLease.owner_id == owner_id,
                    PlayConsolePackageLease.state == "held",
                ),
            ),
        )
        .values(
            owner_kind=owner_kind,
            owner_id=owner_id,
            account_identity_hash=identity_hash,
            state="held",
            updated_at=now,
        )
        .execution_options(synchronize_session=False)
    ).rowcount
    if changed == 1:
        return True
    if current_lease(db, package_name) is not None:
        return False
    try:
        with db.begin_nested():
            db.add(
                PlayConsolePackageLease(
                    package_name=package_name,
                    owner_kind=owner_kind,
                    owner_id=owner_id,
                    account_identity_hash=identity_hash,
                    state="held",
                    acquired_at=now,
                    updated_at=now,
                )
            )
            db.flush()
    except IntegrityError:
        return False
    return True


def set_owned_lease_state(
    db: Session, package_name: str, owner_kind: str, owner_id: str, state: str
) -> bool:
    """Change the lease only if this owner still holds it. Does not commit."""
    if state not in {"held", "released", "blocked"}:
        raise ValueError("Unsupported lease state")
    conditions = [
        PlayConsolePackageLease.package_name == package_name,
        PlayConsolePackageLease.owner_kind == owner_kind,
        PlayConsolePackageLease.owner_id == owner_id,
    ]
    if state == "released":
        # A blocked lease can only be released by explicit reconciliation (see release_blocked_lease).
        conditions.append(PlayConsolePackageLease.state == "held")
    changed = db.execute(
        update(PlayConsolePackageLease)
        .where(*conditions)
        .values(state=state, updated_at=utc_now())
        .execution_options(synchronize_session=False)
    ).rowcount
    current_lease(db, package_name)
    return changed == 1


def release_blocked_lease_after_reconciliation(
    db: Session, package_name: str, owner_kind: str, owner_id: str
) -> bool:
    changed = db.execute(
        update(PlayConsolePackageLease)
        .where(
            PlayConsolePackageLease.package_name == package_name,
            PlayConsolePackageLease.owner_kind == owner_kind,
            PlayConsolePackageLease.owner_id == owner_id,
            PlayConsolePackageLease.state.in_(("blocked", "held")),
        )
        .values(state="released", updated_at=utc_now())
        .execution_options(synchronize_session=False)
    ).rowcount
    current_lease(db, package_name)
    return changed == 1


def browser_job_has_uncertain_mutation(db: Session, job_id: str) -> bool:
    """True when any mutation may have reached Play Console (completed, running or unknown)."""
    return bool(
        db.scalar(
            select(BrowserActionAttempt.id).where(
                BrowserActionAttempt.job_id == job_id,
                BrowserActionAttempt.state.in_(("completed", "running", "unknown")),
                BrowserActionAttempt.action_type.in_(MUTATING_BROWSER_ACTIONS),
            )
        )
    )
