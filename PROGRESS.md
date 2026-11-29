# Progress

## Phase 1 — Foundation

Phase 1 is available on `main` at commit `0fef206`. The dashboard, FastAPI service, SQLite persistence, mock preparation workflow, and initial CI were created and pushed. The mock workflow still does not clone source, build/sign an AAB, contact Play Console, or publish.

## Phase 1.1 — Foundation Hardening

### Completed on `phase-1.1-foundation-hardening`

- Replaced global engine use and destructive test `drop_all` setup with app-owned engines and test-specific temporary SQLite URLs. Added a sentinel-file preservation test.
- Added Alembic environment and an initial migration. New databases receive all tables; existing Phase 1 schemas gain ordered steps and application-scoped idempotency while preserving rows.
- Added psycopg 3 binary driver support.
- Added Argon2 password verification, signed eight-hour bearer tokens, protected application/workflow endpoints, and a dashboard login/logout flow. The API requires `APP_USERNAME`, `APP_PASSWORD`, and a 32-character `APP_AUTH_SECRET` at startup.
- Removed client-supplied approval identities; the API derives the recorded identity from the verified token. Approval transitions use conditional SQL updates in one transaction.
- Added a database unique constraint and race test for idempotent workflow starts.
- Added persisted workflow step order.
- Restricted local API/Vite defaults and Docker host ports to loopback.
- Added strict HTTPS GitHub repository URL validation and expanded `.gitignore`/`.dockerignore` for secrets, keystores, databases, and private artifacts.
- Updated CI for Ruff, isolated database tests, Docker image builds, and `npm ci`.
- Updated README and development plan with Phase 1’s `main` availability and Phase 1.1 usage details.

### Validation

- `python -m pytest -q`: 19 passed (Python 3.15.2; the host has one Starlette/httpx deprecation warning).
- `python -m ruff check backend alembic`: passed.
- `npm ci`: passed; audit reported zero vulnerabilities.
- `npm run build`: passed (Vite 7 production build).
- `git diff --check`: passed.
- Docker is unavailable in the local environment. CI now builds both Docker images; local image builds are not verified.
- PostgreSQL driver is installed from project dependencies, but no PostgreSQL service is available here, so a live PostgreSQL migration/test is not verified.

### Security findings and limits

- Tests only construct applications against per-test temporary SQLite files; they do not import a shared engine or drop application tables.
- The `.env` file remains local and untracked. Operators must choose a strong password and unique signing secret before startup.
- The initial Alembic migration refuses downgrade because dropping the baseline tables would risk losing Phase 1 data.
- Login throttling and multi-user account management are not implemented; this phase provides one configured local account for loopback use.
- Private GitHub access, repository fetching, and Android analysis belong to Phase 2 and have not been implemented.

### GitHub

- Branch: `phase-1.1-foundation-hardening`
- Pull request: [#1 — Phase 1.1: Harden local foundation](https://github.com/DEEPANCHAKKARAVARTHIJ/PlayPublish-AI/pull/1)
- Merge status: not merged.
