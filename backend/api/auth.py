from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jwt import InvalidTokenError

from backend.api.schemas import LoginRequest, TokenRead
from backend.security.auth import LocalAuth

router = APIRouter()
bearer = HTTPBearer(auto_error=False)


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
    auth: LocalAuth | None = request.app.state.auth
    if auth is None:
        raise HTTPException(status_code=503, detail="Local authentication is not configured")
    if not auth.authenticate(payload.username, payload.password.get_secret_value()):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid username or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return TokenRead(access_token=auth.issue_token())
