from hmac import compare_digest

from pwdlib import PasswordHash

password_hasher = PasswordHash.recommended()


class LocalAuth:
    """The single local developer account. Sessions are stored server-side (see sessions.py)."""

    def __init__(self, username: str, password: str, signing_secret: str) -> None:
        if len(password) < 12:
            raise ValueError("APP_PASSWORD must contain at least 12 characters")
        if len(signing_secret) < 32:
            raise ValueError("APP_AUTH_SECRET must contain at least 32 characters")
        self.username = username
        self._password_hash = password_hasher.hash(password)
        self._signing_secret = signing_secret

    @property
    def secret(self) -> str:
        return self._signing_secret

    def authenticate(self, username: str, password: str) -> bool:
        # The password hash is always verified so unknown usernames take the same time.
        username_matches = compare_digest(
            username.casefold().encode(), self.username.casefold().encode()
        )
        password_matches = password_hasher.verify(password, self._password_hash)
        return username_matches and password_matches
