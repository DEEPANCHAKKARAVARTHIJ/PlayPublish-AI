from datetime import UTC, datetime, timedelta
from hmac import compare_digest

import jwt
from jwt import InvalidTokenError
from pwdlib import PasswordHash

TOKEN_ISSUER = "playpublish-ai-local"
TOKEN_TTL = timedelta(hours=8)
password_hasher = PasswordHash.recommended()


class LocalAuth:
    def __init__(self, username: str, password: str, signing_secret: str) -> None:
        if len(password) < 12:
            raise ValueError("APP_PASSWORD must contain at least 12 characters")
        if len(signing_secret) < 32:
            raise ValueError("APP_AUTH_SECRET must contain at least 32 characters")
        self.username = username
        self._password_hash = password_hasher.hash(password)
        self._signing_secret = signing_secret

    def authenticate(self, username: str, password: str) -> bool:
        username_matches = compare_digest(username.encode(), self.username.encode())
        password_matches = password_hasher.verify(password, self._password_hash)
        return username_matches and password_matches

    def issue_token(self) -> str:
        now = datetime.now(UTC)
        return jwt.encode(
            {"sub": self.username, "iss": TOKEN_ISSUER, "iat": now, "exp": now + TOKEN_TTL},
            self._signing_secret,
            algorithm="HS256",
        )

    def read_token(self, token: str) -> str:
        claims = jwt.decode(
            token,
            self._signing_secret,
            algorithms=["HS256"],
            issuer=TOKEN_ISSUER,
            options={"require": ["sub", "iss", "iat", "exp"]},
        )
        return str(claims["sub"])


def verify_token(auth: LocalAuth | None, token: str) -> str:
    if auth is None:
        raise InvalidTokenError("Authentication is not configured")
    return auth.read_token(token)
