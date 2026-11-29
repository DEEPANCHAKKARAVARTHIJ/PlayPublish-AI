# PlayPublish AI

Local-first workspace for preparing Android game releases for Google Play. Phase 1.1 was merged to `main` at `c0b8a2e` (PR #1). Phase 2 adds GitHub repository inspection and evidence-backed Android analysis on `phase-2-github-android-analyzer`; it does not execute Gradle scripts, build/sign Android artifacts, contact Google Play, or publish releases.

## Requirements

- Python 3.11+ (CI uses Python 3.12)
- Node.js 22+ and npm
- Docker Compose optional for local development

## Local setup

```powershell
Copy-Item .env.example .env
```

Set a unique `APP_PASSWORD` (at least 12 characters) and a generated `APP_AUTH_SECRET` (at least 32 characters) in `.env`. For private GitHub repositories, set `GITHUB_TOKEN` to a fine-grained token with read-only Contents and Metadata access to the intended repositories. Public repositories work without it. GitHub tokens are read only by the backend; never put a token in a repository URL.

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
uvicorn backend.main:app --host 127.0.0.1 --port 8000 --reload
```

In another terminal:

```powershell
cd frontend
npm ci
npm run dev
```

Open `http://127.0.0.1:5173`. API docs are at `http://127.0.0.1:8000/docs`; `/api/v1/health` is public. The local bearer session expires after eight hours. Failed login attempts are rate limited.

SQLite at `playpublish.db` is the default. For PostgreSQL, set `DATABASE_URL`, for example `postgresql+psycopg://user:password@localhost:5432/playpublish`. Alembic upgrades run at startup and preserve existing application data. Downgrading the initial/analysis schemas is disabled to prevent destructive data loss.

The API starts a database-backed analysis worker. Queued jobs and reports persist across restarts; a job left in `running` state is requeued during startup. Each repository commit has a bounded three-job retry limit.

## Docker Compose

Set `APP_PASSWORD`, `APP_AUTH_SECRET`, and optionally `GITHUB_TOKEN` in `.env`, then run:

```powershell
docker compose up --build
```

Dashboard: `http://127.0.0.1:8080`. API: `http://127.0.0.1:8000`. Published ports bind to loopback. CORS allows the dashboard on both `localhost` and `127.0.0.1`.

## Connect and analyze a repository

1. Sign in and add an application with `https://github.com/owner/repository`.
2. Select **Open** to validate access and load repository metadata and branches.
3. Choose a branch and one of its recent commits, then select **Analyze project**.
4. Inspect job progress, commit SHA, project metadata, permissions, dependencies, compliance findings, and analysis history.

The authenticated API exposes repository validation/metadata/branches/commits and analysis start/status/history/report/retry endpoints under `/api/v1/applications/{application_id}`. The exact analyzed SHA is stored with the report.

The GitHub client sends requests only to the fixed `api.github.com` host, disables redirects, validates repository paths and refs, applies timeouts and bounded retries, and rejects repositories above the configured limit (`MAX_REPOSITORY_SIZE_MB`, default 250). Static acquisition reads bounded text files into a temporary workspace that is cleaned automatically. Gradle Groovy/Kotlin DSL, manifests/resources, version catalogs, Kotlin/Java and multi-module layouts are inspected without executing repository code. Symlinks, traversal paths, binaries, scripts, hooks, and Gradle are not executed. Missing or unresolved values are marked unknown. Findings retain a source path, evidence, confidence, verification status, and recommendation.

Static analysis cannot prove runtime behavior, complete data collection, SDK provider practices, or legal compliance. Inferred and unknown findings require human review before Play Console declarations.

## Validation

```powershell
python -m pip install -e ".[dev]"
python -m pytest
python -m ruff check backend alembic
cd frontend
npm ci
npm run build
```

CI additionally runs a PostgreSQL 16 migration/API integration test, Docker image builds, and Docker Compose startup/dashboard/health/login smoke checks. To run PostgreSQL integration locally, set `TEST_POSTGRES_URL` to a disposable test database. Tests use isolated databases and do not alter the configured application database.

## Security and release boundary

- GitHub credentials remain in backend environment configuration; tokens are not stored in database records, API responses, browser storage, logs, or model context.
- Repository source is untrusted text. Static analysis never runs source code, Gradle, Git commands/hooks, or repository binaries.
- Local API and Vite defaults bind to loopback. Compose host ports also bind to loopback.
- The existing mock publishing workflow does not upload or publish anything. Production submission and legal/uncertain declarations require human review.

See [DEVELOPMENT_PLAN.md](DEVELOPMENT_PLAN.md) for phase scope and [PROGRESS.md](PROGRESS.md) for merged foundation status, Phase 2 details, and validation limits.
