"""Reproducible dashboard API measurements on controlled, seeded datasets.

    python scripts/perf_dashboard.py --sizes small large --repeat 5 --out perf.json

Creates a throwaway SQLite database per size, seeds deterministic records directly
through the ORM (no network, no workers), then times the dashboard read endpoints and
counts the SQL statements each request executes. Results are medians of --repeat runs
after one warm-up request. Nothing here touches a real database or external service.
"""

from __future__ import annotations

import argparse
import json
import secrets
import statistics
import sys
import tempfile
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

SIZES = {
    # applications, workflow runs per app, events per run, jobs per app, audit rows per app
    "small": (5, 2, 10, 8, 10),
    "large": (60, 6, 40, 40, 60),
}
ENDPOINTS = [
    ("summaries", "/api/v1/applications/summaries"),
    ("overview", "/api/v1/overview"),
    ("activity_first_page", "/api/v1/activity?limit=100"),
    ("activity_search", "/api/v1/activity?limit=100&q=failed"),
    ("activity_one_app", "/api/v1/activity?limit=100&application_id={app}"),
    ("activity_category", "/api/v1/activity?limit=100&category=build"),
    ("activity_export_json", "/api/v1/activity/export?format=json"),
]


def seed(factory, size: str) -> tuple[str, int]:
    from backend.database.models import (
        AnalysisJob,
        Application,
        AssetApproval,
        AssetVersion,
        BuildJob,
        OrchestrationAgentExecution,
        OrchestrationDefinition,
        OrchestrationEvent,
        OrchestrationRun,
        OrchestrationStep,
        RepositoryConnection,
        SanitizedAuditLog,
    )

    apps, runs, events, jobs, audits = SIZES[size]
    base = datetime(2026, 12, 1, tzinfo=UTC)
    rows = 0
    first_app = ""
    with factory() as db:
        definition = OrchestrationDefinition(
            template_key="perf", version=1, name="perf", description="perf", graph={}, fingerprint="0" * 64
        )
        db.add(definition)
        db.flush()
        for a in range(apps):
            app = Application(name=f"Perf {a:03d}", repository_url=f"https://github.com/perf/app{a}")
            db.add(app)
            db.flush()
            first_app = first_app or app.id
            repo = RepositoryConnection(
                application_id=app.id, owner="perf", repository=f"app{a}", visibility="public",
                default_branch="main", repository_size_kb=1,
            )
            db.add(repo)
            db.flush()
            for j in range(jobs):
                at = base + timedelta(minutes=a * 1000 + j)
                status = "failed" if j % 7 == 0 else "completed"
                db.add(AnalysisJob(
                    application_id=app.id, repository_connection_id=repo.id, branch="main",
                    commit_sha=f"{j:040x}", attempt_index=j + 1, status=status, created_at=at, updated_at=at,
                ))
                db.add(BuildJob(
                    application_id=app.id, repository_connection_id=repo.id, branch="main",
                    commit_sha=f"{j:040x}", module_path=":app", variant="release", build_type="aab",
                    attempt_index=j + 1, status=status, created_at=at, updated_at=at,
                ))
                asset = AssetVersion(
                    application_id=app.id, kind="icon", relative_path=f"{app.id}/{j}.png",
                    sha256=f"{j:064x}", size_bytes=10, approved_sha256=f"{j:064x}" if j % 2 else None,
                    created_at=at,
                )
                db.add(asset)
                db.flush()
                if j % 2:
                    db.add(AssetApproval(asset_version_id=asset.id, approved_by="perf", sha256=asset.sha256, created_at=at))
                rows += 4
            for r in range(runs):
                run = OrchestrationRun(
                    application_id=app.id, definition_id=definition.id, template_key=f"perf-{r}",
                    execution_mode="local", idempotency_key=f"perf-{a}-{r}", input_snapshot={},
                    input_fingerprint="0" * 64, requested_by="perf", state="completed",
                    deadline_at=base + timedelta(days=30), created_at=base + timedelta(minutes=a * 1000 + r),
                )
                db.add(run)
                db.flush()
                step = OrchestrationStep(run_id=run.id, step_key="s", agent_key="qa", name="QA")
                db.add(step)
                db.flush()
                for e in range(events):
                    at = base + timedelta(minutes=a * 1000 + r * 100 + e)
                    db.add(OrchestrationEvent(
                        run_id=run.id, event_type="step_failed" if e % 9 == 0 else "step_completed",
                        message=f"Step {e} of run {r}", created_at=at,
                    ))
                    if e % 4 == 0:
                        db.add(OrchestrationAgentExecution(
                            run_id=run.id, step_id=step.id, agent_key="qa", attempt_number=e + 1,
                            worker_id="perf", lease_generation=1, outcome="completed", started_at=at,
                        ))
                        rows += 1
                    rows += 1
            for u in range(audits):
                db.add(SanitizedAuditLog(
                    application_id=app.id, actor="developer", action="publishing_operation",
                    state="unknown" if u % 10 == 0 else "completed",
                    created_at=base + timedelta(minutes=a * 1000 + u),
                ))
                rows += 1
            db.commit()
    return first_app, rows


def measure(size: str, repeat: int) -> dict:
    from fastapi.testclient import TestClient
    from sqlalchemy import event

    from backend.main import create_app

    with tempfile.TemporaryDirectory(prefix="playpublish-perf-") as work:
        # Throwaway credentials generated per run for the temporary database.
        password = secrets.token_urlsafe(18)
        app = create_app(
            database_url=f"sqlite:///{(Path(work) / 'perf.db').as_posix()}",
            auth_username="perf",
            auth_password=password,
            auth_secret=secrets.token_urlsafe(48),
            start_analysis_worker=False,
        )
        statements = {"count": 0}

        @event.listens_for(app.state.engine, "before_cursor_execute")
        def _count(*_args, **_kwargs):
            statements["count"] += 1

        with TestClient(app) as client:
            first_app, rows = seed(app.state.session_factory, size)
            token = client.post(
                "/api/v1/auth/token", json={"username": "perf", "password": password}
            ).json()["access_token"]
            headers = {"Authorization": f"Bearer {token}"}
            results = {}
            for name, template in ENDPOINTS:
                path = template.format(app=first_app)
                response = client.get(path, headers=headers)
                assert response.status_code == 200, (path, response.status_code, response.text[:200])
                timings, counts = [], []
                for _ in range(repeat):
                    statements["count"] = 0
                    started = time.perf_counter()
                    response = client.get(path, headers=headers)
                    timings.append((time.perf_counter() - started) * 1000)
                    counts.append(statements["count"])
                results[name] = {
                    "median_ms": round(statistics.median(timings), 1),
                    "max_ms": round(max(timings), 1),
                    "sql_statements": int(statistics.median(counts)),
                    "response_bytes": len(response.content),
                }
        return {"size": size, "seeded_rows": rows, "applications": SIZES[size][0], "endpoints": results}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--sizes", nargs="+", default=["small", "large"], choices=sorted(SIZES))
    parser.add_argument("--repeat", type=int, default=5)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    report = {
        "python": sys.version.split()[0],
        "database": "sqlite (file, WAL)",
        "measured_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "results": [measure(size, args.repeat) for size in args.sizes],
    }
    text = json.dumps(report, indent=2)
    if args.out:
        args.out.write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
