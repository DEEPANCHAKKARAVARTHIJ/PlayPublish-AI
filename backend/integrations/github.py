"""Bounded GitHub REST access. All requests target the fixed api.github.com host."""

from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from urllib.parse import quote

import httpx

from backend.settings import settings

_CACHE_LOCK = threading.Lock()
_CACHE: OrderedDict[str, tuple[float, dict]] = OrderedDict()
_CACHE_TTL_SECONDS = 20
_CACHE_LIMIT = 512


class GitHubError(RuntimeError):
    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class Repository:
    owner: str
    name: str
    visibility: str
    default_branch: str
    size_kb: int
    full_name: str


class GitHubClient:
    def __init__(self, token: str | None = None, timeout: int | None = None):
        self.token = token
        self.timeout = timeout or settings.github_timeout_seconds

    def _get(
        self, path: str, params: dict | None = None, max_response_bytes: int = 4 * 1024 * 1024
    ) -> dict:
        if not re.fullmatch(r"/repos/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:/.*)?", path):
            raise GitHubError(400, "Invalid GitHub API path")
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        token_scope = hashlib.sha256((self.token or "public").encode()).hexdigest()[:16]
        cache_key = json.dumps([token_scope, path, params], sort_keys=True, separators=(",", ":"))
        now = time.monotonic()
        with _CACHE_LOCK:
            cached = _CACHE.get(cache_key)
            if cached and cached[0] > now:
                _CACHE.move_to_end(cache_key)
                return json.loads(json.dumps(cached[1]))
            if cached:
                _CACHE.pop(cache_key, None)
        rate_limited = False
        for attempt in range(3):
            try:
                with (
                    httpx.Client(
                        base_url="https://api.github.com",
                        timeout=self.timeout,
                        follow_redirects=False,
                        trust_env=False,
                    ) as client,
                    client.stream("GET", path, params=params, headers=headers) as response,
                ):
                    remaining = response.headers.get("X-RateLimit-Remaining")
                    rate_limited = response.status_code == 429 or (
                        response.status_code == 403 and remaining == "0"
                    )
                    if (rate_limited or response.status_code in (500, 502, 503, 504)) and attempt < 2:
                        retry = response.headers.get("Retry-After")
                        reset = response.headers.get("X-RateLimit-Reset")
                        try:
                            delay = float(retry) if retry is not None else 0.2 * (attempt + 1)
                            if rate_limited and reset and retry is None:
                                delay = max(0.0, float(reset) - time.time())
                        except ValueError:
                            delay = 0.2 * (attempt + 1)
                        time.sleep(min(max(delay, 0.1), 2.0))
                        continue
                    if rate_limited:
                        raise GitHubError(429, "GitHub API rate limit reached; retry after a short wait")
                    if response.status_code in (500, 502, 503, 504) and attempt < 2:
                        continue
                    if response.status_code >= 400:
                        message = (
                            "Repository not found or access denied"
                            if response.status_code in (401, 403, 404)
                            else "GitHub request failed"
                        )
                        raise GitHubError(response.status_code, message)
                    body = bytearray()
                    for chunk in response.iter_bytes():
                        body.extend(chunk)
                        if len(body) > max_response_bytes:
                            raise GitHubError(413, "GitHub response exceeds configured limits")
            except httpx.TimeoutException as exc:
                if attempt == 2:
                    raise GitHubError(504, "GitHub request timed out") from exc
                time.sleep(0.2 * (attempt + 1))
                continue
            except httpx.HTTPError as exc:
                if attempt == 2:
                    raise GitHubError(502, "GitHub is temporarily unavailable") from exc
                time.sleep(0.2 * (attempt + 1))
                continue
            try:
                parsed = json.loads(body)
                with _CACHE_LOCK:
                    _CACHE[cache_key] = (time.monotonic() + _CACHE_TTL_SECONDS, parsed)
                    _CACHE.move_to_end(cache_key)
                    while len(_CACHE) > _CACHE_LIMIT:
                        _CACHE.popitem(last=False)
                return json.loads(json.dumps(parsed))
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                raise GitHubError(502, "GitHub returned an invalid response") from exc
        raise GitHubError(502, "GitHub is temporarily unavailable")

    @staticmethod
    def from_url(url: str) -> tuple[str, str]:
        parts = url.removeprefix("https://github.com/").split("/")
        if len(parts) != 2 or any(not re.fullmatch(r"[A-Za-z0-9_.-]+", p) for p in parts):
            raise GitHubError(400, "Invalid GitHub repository URL")
        return parts[0], parts[1]

    def repository(self, owner: str, repo: str) -> Repository:
        item = self._get(f"/repos/{quote(owner, safe='')}/{quote(repo, safe='')}")
        return Repository(
            item["owner"]["login"],
            item["name"],
            item["visibility"],
            item["default_branch"],
            int(item["size"]),
            item["full_name"],
        )

    def branches(self, owner: str, repo: str) -> list[dict]:
        result = self._get(
            f"/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/branches", {"per_page": 100}
        )
        return [{"name": item["name"], "commit_sha": item["commit"]["sha"]} for item in result]

    def commit(self, owner: str, repo: str, ref: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9._/-]{1,255}", ref) or ".." in ref.split("/"):
            raise GitHubError(400, "Invalid branch or commit reference")
        result = self._get(
            f"/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/commits/{quote(ref, safe='')}"
        )
        return result["sha"]

    def commits(self, owner: str, repo: str, branch: str) -> list[dict]:
        if not re.fullmatch(r"[A-Za-z0-9._/-]{1,255}", branch) or ".." in branch.split("/"):
            raise GitHubError(400, "Invalid branch name")
        result = self._get(
            f"/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/commits",
            {"sha": branch, "per_page": 100},
        )
        return [
            {
                "commit_sha": item["sha"],
                "message": item["commit"]["message"].splitlines()[0][:200],
                "date": item["commit"]["author"]["date"],
            }
            for item in result
        ]

    def tree(self, owner: str, repo: str, sha: str) -> list[dict]:
        result = self._get(
            f"/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/git/trees/{quote(sha, safe='')}",
            {"recursive": "1"},
            max_response_bytes=16 * 1024 * 1024,
        )
        if result.get("truncated"):
            raise GitHubError(413, "Repository tree exceeds analysis limits")
        return result.get("tree", [])

    def blob(self, owner: str, repo: str, sha: str) -> bytes:
        result = self._get(
            f"/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/git/blobs/{quote(sha, safe='')}",
            max_response_bytes=2 * 1024 * 1024,
        )
        if result.get("encoding") != "base64":
            raise GitHubError(502, "Unexpected GitHub blob encoding")
        import base64

        return base64.b64decode(result["content"], validate=False)


def configured_client() -> GitHubClient:
    token = settings.github_token.get_secret_value() if settings.github_token else None
    return GitHubClient(token or None)


def token_is_configured() -> bool:
    return bool(settings.github_token and settings.github_token.get_secret_value().strip())
