"""Administrator-controlled signing secret references.

A signing profile never names an arbitrary backend environment variable. It names an
opaque reference inside the dedicated ``PLAYPUBLISH_SIGNING_`` namespace, and the
administrator must bind that reference to specific applications through
``SIGNING_SECRET_BINDINGS`` (JSON: reference -> list of application IDs or package names).

So a profile can never resolve OPENAI_API_KEY, GITHUB_TOKEN, DATABASE_URL, APP_AUTH_SECRET
or another application's keystore password. Secret values are read only at the moment a
trusted signing tool runs and are never returned, logged or stored.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass

from backend.settings import settings

NAMESPACE = "PLAYPUBLISH_SIGNING_"
REFERENCE_PATTERN = r"^PLAYPUBLISH_SIGNING_[A-Z0-9][A-Z0-9_]{0,99}$"
_REFERENCE = re.compile(REFERENCE_PATTERN)


class SigningSecretError(RuntimeError):
    def __init__(self, status: str, message: str) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class SecretScope:
    """The application a secret is being resolved for."""

    application_id: str
    package_name: str | None = None


def valid_reference(name: str) -> bool:
    return bool(_REFERENCE.fullmatch(name or ""))


def bindings() -> dict[str, list[str]]:
    try:
        parsed = json.loads(settings.signing_secret_bindings or "{}")
    except json.JSONDecodeError:
        return {}
    if not isinstance(parsed, dict):
        return {}
    return {
        key: [str(item) for item in value]
        for key, value in parsed.items()
        if valid_reference(key) and isinstance(value, list)
    }


def bound_to(name: str, scope: SecretScope) -> bool:
    allowed = bindings().get(name, [])
    if "*" in allowed and settings.app_env != "production":
        return True
    return scope.application_id in allowed or bool(
        scope.package_name and scope.package_name in allowed
    )


def status(name: str, scope: SecretScope) -> str:
    """Non-secret availability diagnostic: invalid_reference, not_bound, unavailable, available."""
    if not valid_reference(name):
        return "invalid_reference"
    if not bound_to(name, scope):
        return "not_bound"
    return "available" if os.environ.get(name) else "unavailable"


def resolve(name: str, scope: SecretScope) -> str:
    state = status(name, scope)
    if state == "invalid_reference":
        raise SigningSecretError(
            state, f"Signing secret references must use the {NAMESPACE} namespace."
        )
    if state == "not_bound":
        raise SigningSecretError(
            state, "The administrator has not bound this signing secret to the application."
        )
    if state == "unavailable":
        raise SigningSecretError(state, "A referenced signing secret is unavailable on the host.")
    return os.environ[name]


def diagnostics(store_ref: str, key_ref: str, scope: SecretScope) -> dict:
    return {
        "store_password": status(store_ref, scope),
        "key_password": status(key_ref, scope),
        "namespace": NAMESPACE,
    }
