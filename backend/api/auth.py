"""Authentication: HttpOnly cookie sessions for the dashboard, bearer tokens for API clients.

Browser sessions: an opaque token in an HttpOnly, SameSite=Strict cookie (Secure over
HTTPS), a per-session CSRF token required on every state-changing request, an Origin
allowlist, idle and absolute expiry, rotation, logout and logout-everywhere.

API sessions (``POST /auth/token``): opaque bearer tokens for non-browser clients. They
are never read from cookies, so they are not exposed to CSRF, and browsers cannot obtain
them (requests carrying an Origin header are refused).

Login attempts are reserved atomically in the database *before* the password hash is
checked, so concurrent requests and multiple processes share one limit.
"""

from datetime import datetime
from hmac import compare_digest

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.api.schemas import LoginRequest
from backend.database.db import get_db
from backend.database.models import AuthSession
from backend.security import sessions as store
from backend.security.auth import LocalAuth
from backend.settings import settings

router = APIRouter()
INVALID_CREDENTIALS = "Invalid username or password"


class SessionRead(BaseModel):
    username: str
    kind: str
    csrf_token: str | None = None
    idle_expires_at: datetime
    absolute_expires_at: datetime


class TokenRead(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_at: datetime


class SessionSummary(BaseModel):
    id: str
    kind: str
    client_ip: str | None
    created_at: datetime
    last_seen_at: datetime
    absolute_expires_at: datetime
    current: bool


def _unauthorized(detail: str = "Authentication required") -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=detail,
        headers={"WWW-Authenticate": "Bearer"},
    )


def _auth(request: Request) -> LocalAuth:
    auth: LocalAuth | None = request.app.state.auth
    if auth is None:
        raise HTTPException(status_code=503, detail="Local authentication is not configured")
    return auth


def _session_cookie(request: Request) -> str | None:
    return request.cookies.get(store.SECURE_SESSION_COOKIE) or request.cookies.get(
        store.SESSION_COOKIE
    )


def _bearer(request: Request) -> str | None:
    header = request.headers.get("authorization")
    if not header:
        return None
    scheme, _, value = header.partition(" ")
    if scheme.lower() != "bearer" or not value.strip():
        raise _unauthorized()
    return value.strip()


def authenticate_request(request: Request) -> AuthSession:
    """Resolve the session for a request and enforce CSRF/Origin rules for cookies."""
    auth = request.app.state.auth
    if auth is None:
        raise _unauthorized("Authentication is not configured")
    bearer = _bearer(request)
    with request.app.state.session_factory() as db:
        if bearer is not None:
            if not settings.api_token_auth_enabled:
                raise _unauthorized("API token authentication is disabled")
            record, problem = store.load_session(db, bearer, "api")
        else:
            cookie = _session_cookie(request)
            if cookie is None:
                raise _unauthorized()
            record, problem = store.load_session(db, cookie, "browser")
            if record is not None and request.method in store.UNSAFE_METHODS:
                if not store.origin_allowed(request):
                    raise HTTPException(status_code=403, detail="Request origin is not allowed")
                supplied = request.headers.get(store.CSRF_HEADER, "")
                if not compare_digest(supplied, store.csrf_token(auth.secret, record.id)):
                    raise HTTPException(status_code=403, detail="Missing or invalid CSRF token")
        if record is None:
            raise _unauthorized(problem or "Invalid or expired session")
        db.expunge(record)
    request.state.session_id = record.id
    request.state.actor = record.username
    return record


def current_user(request: Request) -> str:
    return authenticate_request(request).username


def current_session(request: Request) -> AuthSession:
    return authenticate_request(request)


def _set_session_cookie(response: Response, request: Request, token: str, record: AuthSession):
    secure = store.cookie_secure(request)
    response.set_cookie(
        store.SECURE_SESSION_COOKIE if secure else store.SESSION_COOKIE,
        token,
        max_age=int((store.aware(record.absolute_expires_at) - store.utc_now()).total_seconds()),
        httponly=True,
        secure=secure,
        samesite="strict",
        path="/",
    )


def _clear_session_cookies(response: Response) -> None:
    response.delete_cookie(store.SESSION_COOKIE, path="/", httponly=True, samesite="strict")
    response.delete_cookie(
        store.SECURE_SESSION_COOKIE, path="/", httponly=True, samesite="strict", secure=True
    )


def _session_read(auth: LocalAuth, record: AuthSession) -> SessionRead:
    return SessionRead(
        username=record.username,
        kind=record.kind,
        csrf_token=store.csrf_token(auth.secret, record.id) if record.kind == "browser" else None,
        idle_expires_at=store.aware(record.idle_expires_at),
        absolute_expires_at=store.aware(record.absolute_expires_at),
    )


def _verify_login(
    request: Request, payload: LoginRequest, db: Session
) -> tuple[LocalAuth, str | None]:
    auth = _auth(request)
    device = store.valid_device_cookie(
        auth.secret, auth.username, request.cookies.get(store.DEVICE_COOKIE)
    )
    buckets = store.login_buckets(
        request, payload.username, auth.username, device is not None, device or ""
    )
    store.cleanup_rate_limits(db)
    for bucket in buckets:
        retry_after = store.reserve_attempt(db, bucket)
        if retry_after is not None:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many login attempts; retry later",
                headers={"Retry-After": str(retry_after)},
            )
    if not auth.authenticate(payload.username, payload.password.get_secret_value()):
        raise _unauthorized(INVALID_CREDENTIALS)
    store.clear_buckets(db, [bucket.key for bucket in buckets])
    return auth, device


@router.post("/auth/login", response_model=SessionRead)
def login(
    payload: LoginRequest, request: Request, response: Response, db: Session = Depends(get_db)
) -> SessionRead:
    if not store.origin_allowed(request):
        raise HTTPException(status_code=403, detail="Request origin is not allowed")
    auth, device = _verify_login(request, payload, db)
    previous = _session_cookie(request)
    if previous:
        # Session fixation protection: a login always replaces any presented session.
        existing = db.scalar(
            select(AuthSession).where(AuthSession.token_hash == store.token_hash(previous))
        )
        if existing is not None:
            store.revoke_session(db, existing.id, "replaced_by_login")
    store.cleanup_sessions(db)
    record, token = store.create_session(
        db, username=auth.username, kind="browser", request=request
    )
    _set_session_cookie(response, request, token, record)
    if device is None:
        response.set_cookie(
            store.DEVICE_COOKIE,
            store.new_device_cookie(auth.secret, auth.username),
            max_age=store.DEVICE_COOKIE_MAX_AGE,
            httponly=True,
            secure=store.cookie_secure(request),
            samesite="strict",
            path="/api/v1/auth",
        )
    return _session_read(auth, record)


@router.post("/auth/token", response_model=TokenRead)
def issue_api_token(
    payload: LoginRequest, request: Request, db: Session = Depends(get_db)
) -> TokenRead:
    if not settings.api_token_auth_enabled:
        raise HTTPException(status_code=404, detail="API token authentication is disabled")
    if request.headers.get("origin") or request.headers.get("sec-fetch-mode") == "cors":
        raise HTTPException(status_code=403, detail="Browsers must use the cookie session login")
    auth, _ = _verify_login(request, payload, db)
    record, token = store.create_session(db, username=auth.username, kind="api", request=request)
    return TokenRead(access_token=token, expires_at=store.aware(record.absolute_expires_at))


@router.get("/auth/session", response_model=SessionRead)
def read_session(request: Request, record: AuthSession = Depends(current_session)) -> SessionRead:
    return _session_read(_auth(request), record)


@router.post("/auth/session/rotate", response_model=SessionRead)
def rotate(
    request: Request,
    response: Response,
    record: AuthSession = Depends(current_session),
    db: Session = Depends(get_db),
) -> SessionRead:
    if record.kind != "browser":
        raise HTTPException(status_code=400, detail="Only browser sessions are rotated")
    try:
        new_record, token = store.rotate_session(db, record, request)
    except PermissionError as exc:
        raise _unauthorized(str(exc)) from exc
    _set_session_cookie(response, request, token, new_record)
    return _session_read(_auth(request), new_record)


@router.get("/auth/sessions", response_model=list[SessionSummary])
def list_sessions(
    record: AuthSession = Depends(current_session), db: Session = Depends(get_db)
) -> list[SessionSummary]:
    now = store.utc_now()
    rows = db.scalars(
        select(AuthSession)
        .where(AuthSession.username == record.username, AuthSession.revoked_at.is_(None))
        .order_by(AuthSession.created_at.desc())
        .limit(100)
    ).all()
    return [
        SessionSummary(
            id=row.id,
            kind=row.kind,
            client_ip=row.client_ip,
            created_at=store.aware(row.created_at),
            last_seen_at=store.aware(row.last_seen_at),
            absolute_expires_at=store.aware(row.absolute_expires_at),
            current=row.id == record.id,
        )
        for row in rows
        if store.session_problem(row, row.kind, now) is None
    ]


@router.post("/auth/logout", status_code=204)
def logout(
    response: Response,
    record: AuthSession = Depends(current_session),
    db: Session = Depends(get_db),
) -> Response:
    store.revoke_session(db, record.id, "logout")
    _clear_session_cookies(response)
    response.status_code = 204
    return response


@router.post("/auth/logout-all")
def logout_all(
    response: Response,
    record: AuthSession = Depends(current_session),
    db: Session = Depends(get_db),
) -> dict:
    revoked = store.revoke_all(db, record.username, "logout_all")
    _clear_session_cookies(response)
    return {"revoked_sessions": revoked}
