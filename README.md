# PlayPublish AI

Local-first workspace for preparing Android game releases for Google Play. Phase 1 establishes the API, durable workflow state, approval checkpoints, dashboard shell, and a mock publishing preparation flow.

> The mock workflow is explicitly non-operational: it does not clone repositories, build/sign Android artifacts, contact Google Play, or publish releases.

## Requirements

- Python 3.11+ (CI uses Python 3.12)
- Node.js 22+ and npm (CI uses Node 22)
- Docker Compose is optional; Docker is not required for direct local development

## Run locally

```powershell
Copy-Item .env.example .env
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
uvicorn backend.main:app --reload
```

In a second terminal:

```powershell
cd frontend
npm install
npm run dev
```

Open `http://localhost:5173`; API docs are at `http://localhost:8000/docs`. The default database is `playpublish.db` in the working directory. Use `DATABASE_URL` to select PostgreSQL.

## Mock workflow API

1. `POST /api/v1/applications` with `name` and `repository_url`.
2. `POST /api/v1/applications/{id}/workflows/mock-publish` with an `idempotency_key`.
3. Inspect the stored run at `GET /api/v1/workflows/{id}`.
4. Resolve the pending approval at `POST /api/v1/workflows/{id}/approvals/{approval_id}`.

Use a unique idempotency key for each intended run. The current demo ends at an explicit approval checkpoint; approval does not publish anything.

## Test and build

```powershell
python -m pip install -e ".[dev]"
python -m pytest
cd frontend
npm install
npm run build
```

Or, with Docker installed, run `docker compose up --build` and open `http://localhost:8080`.

## Configuration and security

Copy `.env.example` to `.env` for local settings. Never commit `.env`, signing keys, service-account JSON, or API credentials. Keep real credentials outside model prompts and restrict Google service-account access to the least privilege needed. Builds and repository analysis are not implemented in Phase 1.

## Google Play boundaries

The Developer Publishing API supports existing-app AAB uploads, track/release management, and store listing text and images through edits. First-time Console setup and legal consents are outside this API; declarations and approval-sensitive actions must stay with a human. See the official [API overview](https://developers.google.com/android-publisher), [Edits limitations](https://developers.google.com/android-publisher/edits/), and [testing requirements](https://support.google.com/googleplay/android-developer/answer/14151465?hl=en).

## Project status

See [DEVELOPMENT_PLAN.md](DEVELOPMENT_PLAN.md) for phase scope and [PROGRESS.md](PROGRESS.md) for implementation status and limits.
