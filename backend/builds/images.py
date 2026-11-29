"""Validation helpers for immutable container image references."""

from __future__ import annotations

import re

_LOCAL_IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}\Z")
_REGISTRY_DIGEST = re.compile(
    r"[a-z0-9][a-z0-9._:/-]{0,180}@sha256:[0-9a-f]{64}\Z"
)


def is_immutable_image_reference(value: str | None) -> bool:
    """Accept local content IDs or registry references pinned to a SHA-256 digest."""
    if not value:
        return False
    return bool(_LOCAL_IMAGE_ID.fullmatch(value) or _REGISTRY_DIGEST.fullmatch(value))
