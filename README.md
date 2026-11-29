# PlayPublish AI

Local-first workspace for preparing Android game releases for Google Play. Phase 1 is on `main` at commit `0fef206`. Phase 1.1 hardens local persistence, authentication, workflow state changes, and CI. The publishing workflow remains a non-operational mock: it does not clone repositories, build/sign Android artifacts, contact Google Play, or publish releases.

## Requirements

- Python 3.11+ (CI uses Python 3.12)
- Node.js 22+ and npm
- Docker Compose is optional for local development; CI validates both Docker images

## Local setup

```powershell
Copy-Item .env.example .env
```

Set a unique local `APP_PASSWORD` of at least 12 characters in `.env`. Generate a signing secret with `python -c "import secrets; print(secrets.token_urlsafe(48))"` and paste the result into `APP_AUTH_SECRET`. Keep `.env` private; it is excluded from Git and Docker build contexts.

Then install and run the API:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
uvicorn backend.main:app --host 127.0.0.1 --port 8000 --reload
```

In a second terminal:

```powershell
cd frontend
npm ci
npm run dev
```

Open `http://127.0.0.1:5173`. API docs are at `http://127.0.0.1:8000/docs`; `/api/v1/health` is the only unauthenticated API route. Sign in with the local username and password from `.env`. The API issues an eight-hour signed bearer token; the dashboard keeps it in the current browser session. Approval identity is read from that token.

SQLite at `playpublish.db` is the default. Set `DATABASE_URL` for PostgreSQL, for example `postgresql+psycopg://user:password@localhost:5432/playpublish`. Alembic migrations run at API startup. The baseline migration adopts the Phase 1 schema and preserves its rows; its downgrade is intentionally disabled to avoid deleting user data.

## Docker Compose

Set `APP_PASSWORD` and `APP_AUTH_SECRET` in `.env`, then run:

```powershell
docker compose up --build
```

The dashboard is at `http://127.0.0.1:8080`; the API is at `http://127.0.0.1:8000`. Host ports are bound to loopback. The API container listens on its internal interface for Compose networking.

## Mock workflow API

After signing in, include `Authorization: Bearer <access_token>` on requests:

1. `POST /api/v1/applications` with `name` and a canonical GitHub URL such as `https://github.com/owner/repository`.
2. `POST /api/v1/applications/{id}/workflows/mock-publish` with an `idempotency_key`.
3. Inspect the stored run at `GET /api/v1/workflows/{id}`.
4. Resolve the pending approval at `POST /api/v1/workflows/{id}/approvals/{approval_id}` with only `{"approved": true|false}`.

Use a unique idempotency key for each intended run. A unique database constraint makes concurrent duplicate starts resolve to one run. Approval decisions are single-use atomic transitions. The approved mock run does not publish anything.

## Tests, lint, and frontend build

```powershell
python -m pip install -e ".[dev]"
python -m pytest
python -m ruff check backend alembic
cd frontend
npm ci
npm run build
```

The test app requires a temporary database URL per test fixture. Tests do not call `drop_all` or connect to the configured application database. GitHub Actions runs tests, Ruff, `npm ci`, the frontend build, and both Docker image builds.

## Security notes and boundaries

- API and Vite development server default to loopback. Compose host ports are loopback-only.
- Login passwords are verified with Argon2; session tokens are signed with `APP_AUTH_SECRET` and expire after eight hours.
- The approval endpoint rejects client-supplied identity fields and records the authenticated username.
- Private keys, signing stores, local environment files, databases, credentials, and generated artifacts are excluded from Git and Docker contexts.
- GitHub URLs are restricted to HTTPS `github.com/{owner}/{repository}` paths. Repository fetching and code analysis are not part of this phase.
- No Android build scripts or repository source are executed by the current application.

The Developer Publishing API supports existing-app AAB uploads, track/release management, and store listing text and images through edits. First-time Console setup and legal consents remain outside the API; declarations and approval-sensitive actions stay with a human. See the official [API overview](https://developers.google.com/android-publisher), [Edits limitations](https://developers.google.com/android-publisher/edits/), and [testing requirements](https://support.google.com/googleplay/android-developer/answer/14151465?hl=en).

## Project status

See [DEVELOPMENT_PLAN.md](DEVELOPMENT_PLAN.md) for phase scope and [PROGRESS.md](PROGRESS.md) for Phase 1.1 changes, validation, and PR status.
