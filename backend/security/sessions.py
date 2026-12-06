"""Server-side sessions, CSRF tokens and database-backed login rate limiting.

Everything here is shared through the database, so several backend processes (or
restarts) see the same sessions and the same login attempt counters.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import math
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from fastapi import Request
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.database.models import AuthRateLimit, AuthSession
from backend.settings import settings

SESSION_COOKIE = "pp_session"
SECURE_SESSION_COOKIE = "__Host-pp_session"
DEVICE_COOKIE = "pp_device"
CSRF_HEADER = "X-CSRF-Token"
ROTATION_GRACE = timedelta(seconds=30)
TOUCH_INTERVAL = timedelta(seconds=60)
DEVICE_COOKIE_MAX_AGE = 180 * 24 * 3600
UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def _bulk(db: Session, statement):
    """Bulk UPDATE/DELETE without in-Python evaluation against loaded (naive) objects."""
    return db.execute(statement.execution_options(synchronize_session=False))


def utc_now() -> datetime:
    return datetime.now(UTC)


def aware(value: datetime) -> datetime:
    """SQLite returns naive datetimes; every stored timestamp is UTC."""
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:40]


# ---------------------------------------------------------------- client identity


def _networks(value: str) -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    networks = []
    for item in value.split(","):
        item = item.strip()
        if not item:
            continue
        try:
            networks.append(ipaddress.ip_network(item, strict=False))
        except ValueError:
            continue
    return networks


def _trusted(address: str, networks) -> bool:
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:
        return False
    return any(parsed in network for network in networks)


def _peer(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def client_ip(request: Request) -> str:
    """Client address. X-Forwarded-For is honoured only when the peer is a trusted proxy,
    and then the right-most untrusted hop is used (left-most entries are client-controlled)."""
    peer = _peer(request)
    networks = _networks(settings.trusted_proxies)
    if not networks or not _trusted(peer, networks):
        return peer
    forwarded = request.headers.get("x-forwarded-for", "")
    hops = [hop.strip() for hop in forwarded.split(",") if hop.strip()]
    for hop in reversed(hops):
        if not _trusted(hop, networks):
            try:
                return str(ipaddress.ip_address(hop))
            except ValueError:
                return peer
    return peer


def request_is_https(request: Request) -> bool:
    if request.url.scheme == "https":
        return True
    networks = _networks(settings.trusted_proxies)
    if networks and _trusted(_peer(request), networks):
        proto = request.headers.get("x-forwarded-proto", "").split(",")[-1].strip().lower()
        return proto == "https"
    return False


def cookie_secure(request: Request) -> bool:
    if settings.session_cookie_secure == "true":
        return True
    if settings.session_cookie_secure == "false":
        return False
    return request_is_https(request)


def rate_limit_client_key(address: str) -> str:
    """IPv6 clients are grouped by /64 so address rotation cannot create unbounded buckets."""
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:
        return address[:64]
    if parsed.version == 6 and not parsed.is_loopback:
        return str(ipaddress.ip_network(f"{parsed}/64", strict=False))
    return str(parsed)


# ---------------------------------------------------------------- origin checks


def origin_allowed(request: Request) -> bool:
    """Browser requests must come from a configured dashboard origin or the API itself."""
    origin = request.headers.get("origin")
    if origin is None:
        fetch_site = request.headers.get("sec-fetch-site")
        return fetch_site in (None, "same-origin", "same-site", "none")
    origin = origin.rstrip("/")
    if origin == "null":
        return False
    own = f"{request.url.scheme}://{request.headers.get('host', '')}"
    return origin in settings.allowed_origins or origin == own


# ---------------------------------------------------------------- rate limiting


@dataclass(frozen=True)
class Bucket:
    key: str
    limit: int
    window_seconds: int


def login_buckets(
    request: Request, username: str, configured_username: str | None, device_ok: bool, device: str
) -> list[Bucket]:
    client = Bucket(
        "c:" + _digest(rate_limit_client_key(client_ip(request))),
        settings.login_client_limit,
        settings.login_client_window_seconds,
    )
    if device_ok:
        # A browser that previously signed in successfully has its own allowance, so an
        # attacker exhausting the account-wide bucket cannot lock the developer out.
        account = Bucket(
            "d:" + _digest(device),
            settings.login_client_limit,
            settings.login_client_window_seconds,
        )
    else:
        known = configured_username is not None and hmac.compare_digest(
            username.casefold().encode(), configured_username.casefold().encode()
        )
        # Every unknown username shares one bucket: varying usernames neither multiplies
        # the allowance nor creates unbounded records.
        account = Bucket(
            "a:" + _digest(configured_username.casefold() if known else "*unknown*"),
            settings.login_account_limit,
            settings.login_account_window_seconds,
        )
    return [client, account]


def reserve_attempt(db: Session, bucket: Bucket, now: datetime | None = None) -> int | None:
    """Atomically reserve one attempt. Returns None when reserved, else Retry-After seconds."""
    now = now or utc_now()
    window = timedelta(seconds=bucket.window_seconds)
    for _ in range(4):
        _bulk(
            db,
            update(AuthRateLimit)
            .where(AuthRateLimit.bucket == bucket.key, AuthRateLimit.window_ends_at <= now)
            .values(attempts=0, window_started_at=now, window_ends_at=now + window),
        )
        reserved = _bulk(
            db,
            update(AuthRateLimit)
            .where(
                AuthRateLimit.bucket == bucket.key,
                AuthRateLimit.attempts < bucket.limit,
                AuthRateLimit.window_ends_at > now,
            )
            .values(attempts=AuthRateLimit.attempts + 1),
        )
        if reserved.rowcount == 1:
            db.commit()
            return None
        row = db.execute(
            select(AuthRateLimit.window_ends_at).where(AuthRateLimit.bucket == bucket.key)
        ).scalar_one_or_none()
        if row is None:
            try:
                db.add(
                    AuthRateLimit(
                        bucket=bucket.key,
                        attempts=1,
                        window_started_at=now,
                        window_ends_at=now + window,
                    )
                )
                db.commit()
                return None
            except IntegrityError:
                db.rollback()
                continue
        db.commit()
        return max(1, math.ceil((aware(row) - now).total_seconds()))
    return bucket.window_seconds


def clear_buckets(db: Session, keys: list[str]) -> None:
    _bulk(db, delete(AuthRateLimit).where(AuthRateLimit.bucket.in_(keys)))
    db.commit()


def cleanup_rate_limits(db: Session, now: datetime | None = None) -> int:
    result = _bulk(
        db, delete(AuthRateLimit).where(AuthRateLimit.window_ends_at <= (now or utc_now()))
    )
    db.commit()
    return result.rowcount or 0


# ---------------------------------------------------------------- device cookies


def device_signature(secret: str, username: str, nonce: str) -> str:
    message = f"device:{username.casefold()}:{nonce}".encode()
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def new_device_cookie(secret: str, username: str) -> str:
    nonce = secrets.token_urlsafe(18)
    return f"{nonce}.{device_signature(secret, username, nonce)}"


def valid_device_cookie(secret: str, username: str, value: str | None) -> str | None:
    if not value or "." not in value or len(value) > 200:
        return None
    nonce, signature = value.rsplit(".", 1)
    expected = device_signature(secret, username, nonce)
    return nonce if hmac.compare_digest(signature, expected) else None


# ---------------------------------------------------------------- sessions


def csrf_token(secret: str, session_id: str) -> str:
    return hmac.new(secret.encode(), f"csrf:{session_id}".encode(), hashlib.sha256).hexdigest()


def create_session(
    db: Session,
    *,
    username: str,
    kind: str,
    request: Request,
    absolute_expires_at: datetime | None = None,
) -> tuple[AuthSession, str]:
    now = utc_now()
    token = ("ppa_" if kind == "api" else "pps_") + secrets.token_urlsafe(32)
    absolute = absolute_expires_at or now + timedelta(hours=settings.session_absolute_hours)
    record = AuthSession(
        token_hash=token_hash(token),
        kind=kind,
        username=username,
        client_ip=client_ip(request)[:64],
        created_at=now,
        last_seen_at=now,
        idle_expires_at=min(absolute, now + timedelta(minutes=settings.session_idle_minutes)),
        absolute_expires_at=absolute,
    )
    db.add(record)
    db.commit()
    return record, token


def session_problem(record: AuthSession | None, kind: str, now: datetime) -> str | None:
    if record is None or record.kind != kind:
        return "Invalid or expired session"
    if record.revoked_at is not None:
        return "Session has been signed out"
    if record.rotated_at is not None and now > aware(record.rotated_at) + ROTATION_GRACE:
        return "Session has been rotated"
    if now >= aware(record.absolute_expires_at):
        return "Session has expired"
    if now >= aware(record.idle_expires_at):
        return "Session expired after inactivity"
    return None


def load_session(db: Session, token: str, kind: str) -> tuple[AuthSession | None, str | None]:
    now = utc_now()
    record = db.scalar(select(AuthSession).where(AuthSession.token_hash == token_hash(token)))
    problem = session_problem(record, kind, now)
    if problem:
        return None, problem
    if now - aware(record.last_seen_at) >= TOUCH_INTERVAL:
        _bulk(
            db,
            update(AuthSession)
            .where(AuthSession.id == record.id, AuthSession.revoked_at.is_(None))
            .values(
                last_seen_at=now,
                idle_expires_at=min(
                    aware(record.absolute_expires_at),
                    now + timedelta(minutes=settings.session_idle_minutes),
                ),
            ),
        )
        db.commit()
    return record, None


def revoke_session(db: Session, session_id: str, reason: str) -> None:
    _bulk(
        db,
        update(AuthSession)
        .where(AuthSession.id == session_id, AuthSession.revoked_at.is_(None))
        .values(revoked_at=utc_now(), revoked_reason=reason),
    )
    db.commit()


def revoke_all(db: Session, username: str, reason: str) -> int:
    result = _bulk(
        db,
        update(AuthSession)
        .where(AuthSession.username == username, AuthSession.revoked_at.is_(None))
        .values(revoked_at=utc_now(), revoked_reason=reason),
    )
    db.commit()
    return result.rowcount or 0


def rotate_session(db: Session, record: AuthSession, request: Request) -> tuple[AuthSession, str]:
    """Issue a new token for the same login; the old one stops working after a short grace."""
    marked = _bulk(
        db,
        update(AuthSession)
        .where(
            AuthSession.id == record.id,
            AuthSession.revoked_at.is_(None),
            AuthSession.rotated_at.is_(None),
        )
        .values(rotated_at=utc_now()),
    )
    db.commit()
    if marked.rowcount != 1:
        raise PermissionError("Session was already rotated or revoked")
    return create_session(
        db,
        username=record.username,
        kind=record.kind,
        request=request,
        absolute_expires_at=aware(record.absolute_expires_at),
    )


def cleanup_sessions(db: Session, now: datetime | None = None) -> int:
    now = now or utc_now()
    result = _bulk(
        db,
        delete(AuthSession).where(
            (AuthSession.absolute_expires_at < now - timedelta(days=1))
            | (AuthSession.revoked_at < now - timedelta(days=7))
        ),
    )
    db.commit()
    return result.rowcount or 0
