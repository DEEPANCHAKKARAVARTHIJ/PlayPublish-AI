"""Controlled backend for local dashboard browser tests. Never use in production.

It runs the real PlayPublish API with mock Google Play, mock AI and an isolated
database. The only substitution: hosted privacy-policy checks for the reserved
``policy.fixture.test`` host are answered locally with the report's current policy
text, so the compliance flow can be completed offline. No request leaves the machine.
"""

from __future__ import annotations

import http.client
import os
import sys
from pathlib import Path
from urllib.parse import urlsplit

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

FIXTURE_HOST = "policy.fixture.test"


def install_policy_host() -> None:
    from sqlalchemy import create_engine, select
    from sqlalchemy.orm import Session

    from backend import compliance
    from backend.database.models import PrivacyPolicyVersion

    engine = create_engine(os.environ["DATABASE_URL"], connect_args={"check_same_thread": False})
    original = compliance._public_https_url

    def public_https_url(url: str):
        if urlsplit(url).hostname == FIXTURE_HOST:
            return FIXTURE_HOST, []
        return original(url)

    class FixtureResponse:
        status = 200

        def __init__(self, body: bytes):
            self.body = body

        def getheader(self, name, default=None):
            return {"Content-Type": "text/plain; charset=utf-8", "Content-Length": str(len(self.body))}.get(name, default)

        def read(self, _limit):
            return self.body

    real_connection = http.client.HTTPSConnection

    class FixtureConnection(real_connection):
        def __init__(self, host, *args, **kwargs):
            self._fixture = host == FIXTURE_HOST
            self._target = "/"
            if not self._fixture:
                super().__init__(host, *args, **kwargs)

        def request(self, method, target, *args, **kwargs):
            if not self._fixture:
                return super().request(method, target, *args, **kwargs)
            self._target = target

        def getresponse(self):
            if not self._fixture:
                return super().getresponse()
            report_id = self._target.strip("/").split("/")[-1]
            with Session(engine) as db:
                policy = db.scalar(
                    select(PrivacyPolicyVersion)
                    .where(PrivacyPolicyVersion.report_id == report_id)
                    .order_by(PrivacyPolicyVersion.version_number.desc())
                )
            return FixtureResponse((policy.content_markdown if policy else "").encode("utf-8"))

        def close(self):
            if not self._fixture:
                super().close()

    compliance._public_https_url = public_https_url
    http.client.HTTPSConnection = FixtureConnection


def main() -> None:
    import uvicorn

    install_policy_host()
    from backend.main import app

    uvicorn.run(app, host="127.0.0.1", port=int(os.environ.get("FIXTURE_API_PORT", "8765")), log_level="warning")


if __name__ == "__main__":
    main()
