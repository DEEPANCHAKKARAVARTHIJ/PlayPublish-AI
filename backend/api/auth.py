from collections import defaultdict, deque
from threading import Lock
from time import monotonic

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jwt import InvalidTokenError

from backend.api.schemas import LoginRequest, TokenRead
from backend.security.auth import LocalAuth

router = APIRouter()
bearer = HTTPBearer(auto_error=False)
_attempts: dict[str, deque[float]] = defaultdict(deque)
_attempts_lock = Lock()
LOGIN_ATTEMPT_LIMIT = 8
LOGIN_WINDOW_SECONDS = 60


def current_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
) -> str:
    return get_current_user(request.app.state.auth, credentials)


def get_current_user(auth: LocalAuth, credentials: HTTPAuthorizationCredentials | None) -> str:
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
            headers={"WWW-Authenticate": "Bearer"},
        )
    try:
        if auth is None:
            raise InvalidTokenError("Authentication is not configured")
        return auth.read_token(credentials.credentials)
    except InvalidTokenError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired session",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc


@router.post("/auth/login", response_model=TokenRead)
def login(payload: LoginRequest, request: Request) -> TokenRead:
    key = f"{request.client.host if request.client else 'unknown'}:{payload.username.casefold()}"
    now = monotonic()
    with _attempts_lock:
        if len(_attempts) >= 10_000:
            expired = [
                attempt_key
                for attempt_key, queue in _attempts.items()
                if not queue or queue[-1] <= now - LOGIN_WINDOW_SECONDS
            ]
            for attempt_key in expired:
                _attempts.pop(attempt_key, None)
        if key not in _attempts and len(_attempts) >= 10_000:
            raise HTTPException(status_code=429, detail="Too many login attempts; retry later")
        attempts = _attempts[key]
        while attempts and attempts[0] <= now - LOGIN_WINDOW_SECONDS:
            attempts.popleft()
        if len(attempts) >= LOGIN_ATTEMPT_LIMIT:
            raise HTTPException(status_code=429, detail="Too many login attempts; retry later")
    auth: LocalAuth | None = request.app.state.auth
    if auth is None:
        raise HTTPException(status_code=503, detail="Local authentication is not configured")
    if not auth.authenticate(payload.username, payload.password.get_secret_value()):
        with _attempts_lock:
            _attempts[key].append(now)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid username or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    with _attempts_lock:
        _attempts.pop(key, None)
    return TokenRead(access_token=auth.issue_token())
