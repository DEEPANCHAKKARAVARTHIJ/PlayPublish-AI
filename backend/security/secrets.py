"""Shared secret recognition, comment stripping, and output redaction helpers."""

from __future__ import annotations

import re

_ASSIGNMENT = re.compile(
    r"(?i)(?P<key>authorization|password|passwd|secret|token|api[_-]?key|"
    r"storepassword|keypassword|signingconfig|private[_-]?key)"
    r"(?P<sep>\s*[:=]\s*)(?P<value>[^\s,;]+)"
)
_BEARER = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]+=*")
_URL_CREDENTIALS = re.compile(r"(?i)(https?://)[^/@\s]+:[^/@\s]+@")
_QUERY_SECRET = re.compile(r"(?i)(https?://[^\s?]+\?)[^\s]+")
_PRIVATE_KEY = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.DOTALL,
)


def redact_secrets(value: str, limit: int = 1000) -> str:
    """Redact common credentials before evidence or subprocess output is persisted."""
    value = _PRIVATE_KEY.sub("[private key redacted]", value)
    value = _ASSIGNMENT.sub(lambda match: f"{match['key']}=[redacted]", value)
    value = _BEARER.sub("Bearer [redacted]", value)
    value = _URL_CREDENTIALS.sub(r"\1[redacted]@", value)
    value = _QUERY_SECRET.sub(r"\1[redacted]", value)
    return value[:limit]


def strip_comments(text: str, *, xml: bool = False, toml: bool = False) -> str:
    """Blank comments without shifting line numbers or matching comment-only settings."""
    chars = list(text)
    index = 0
    quote: str | None = None
    escaped = False
    line_comment = False
    block_comment = False
    xml_comment = False
    while index < len(chars):
        pair = "".join(chars[index : index + 2])
        triple = "".join(chars[index : index + 3])
        if xml_comment:
            if triple == "-->":
                for offset in range(3):
                    chars[index + offset] = " "
                xml_comment = False
                index += 3
                continue
            if chars[index] != "\n":
                chars[index] = " "
            index += 1
            continue
        if line_comment:
            if chars[index] == "\n":
                line_comment = False
            else:
                chars[index] = " "
            index += 1
            continue
        if block_comment:
            if pair == "*/":
                chars[index] = chars[index + 1] = " "
                block_comment = False
                index += 2
                continue
            if chars[index] != "\n":
                chars[index] = " "
            index += 1
            continue
        if quote:
            if escaped:
                escaped = False
            elif chars[index] == "\\":
                escaped = True
            elif chars[index] == quote:
                quote = None
            index += 1
            continue
        if chars[index] in ("'", '"', "`"):
            quote = chars[index]
            index += 1
            continue
        if xml and triple == "<!--":
            for offset in range(4):
                chars[index + offset] = " "
            xml_comment = True
            index += 4
            continue
        if not xml and pair == "//":
            chars[index] = chars[index + 1] = " "
            line_comment = True
            index += 2
            continue
        if not xml and pair == "/*":
            chars[index] = chars[index + 1] = " "
            block_comment = True
            index += 2
            continue
        if toml and chars[index] == "#":
            line_comment = True
            index += 1
            continue
        index += 1
    return "".join(chars)
