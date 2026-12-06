# Environment configuration guide

All configuration is read by the backend from environment variables or an untracked `.env` file (copy `.env.example`). Secrets stay on the backend: the dashboard only ever sees whether something is configured, never its value or any private key path. **Settings → Environment readiness** shows each component as *not configured*, *configured*, *tested* (used successfully by this installation) or *independently verified* (real external acceptance evidence; nothing has reached this state yet).

## Required

| Variable | Purpose |
| --- | --- |
| `APP_USERNAME` | Local sign-in user (default `developer`). |
| `APP_PASSWORD` | Local sign-in password, at least 12 characters. |
| `APP_AUTH_SECRET` | HMAC key for CSRF tokens and device cookies, at least 32 random characters. Rotating it invalidates CSRF tokens and device cookies. |
| `DATABASE_URL` | Defaults to SQLite `sqlite:///./playpublish.db`; use `postgresql+psycopg://…` for PostgreSQL. Migrations run at startup. |
| `CORS_ORIGINS` | Comma-separated exact dashboard origins allowed to call the API with credentials (`*` is ignored). |

## Sessions and web protection (Phase 11)

| Variable | Purpose |
| --- | --- |
| `SESSION_IDLE_MINUTES`, `SESSION_ABSOLUTE_HOURS` | Idle timeout (30) and absolute lifetime (12) of every session. |
| `SESSION_COOKIE_SECURE` | `auto` (Secure over HTTPS), `true` (required beyond loopback) or `false`. |
| `API_TOKEN_AUTH_ENABLED` | Allow `POST /auth/token` bearer tokens for non-browser clients (default `true`). |
| `LOGIN_CLIENT_LIMIT`, `LOGIN_CLIENT_WINDOW_SECONDS` | Failed-login allowance per client address (10 per 5 minutes). |
| `LOGIN_ACCOUNT_LIMIT`, `LOGIN_ACCOUNT_WINDOW_SECONDS` | Account-wide allowance (50 per 15 minutes); recognised developer browsers are exempt. |
| `TRUSTED_PROXIES` | Proxy IPs/CIDRs whose forwarded headers are trusted. Empty by default. |
| `ALLOWED_HOSTS` | Host header allowlist. |
| `MAX_REQUEST_BODY_MB` | Upload size limit (default 32); JSON bodies are limited to 2 MiB. |
| `EXPOSE_API_DOCS` | Serve OpenAPI and docs at `/api/docs` (default off). |
| `SIGNING_SECRET_BINDINGS` | JSON binding `PLAYPUBLISH_SIGNING_*` references to application IDs or package names. |

## GitHub

| Variable | Purpose |
| --- | --- |
| `GITHUB_TOKEN` | Optional fine-grained token with read-only Contents and Metadata. Public repositories work without it. Never put a token in a repository URL. |

## Analysis and builds

| Variable | Purpose |
| --- | --- |
| `ANALYSIS_TIMEOUT_SECONDS` | Static analysis deadline. |
| `BUILD_WORKER_IMAGE` | Digest-pinned, administrator-provisioned Android build image (see `build-worker/README.md`). Required for real builds. |
| `BUILD_VALIDATOR_IMAGE` | Digest-pinned independent artifact validator image. Required for publishable artifacts. |
| `BUILD_WORKER_NETWORK` | `none` (default) or `restricted:<network>`; unrestricted networking is refused. |
| `BUILD_WORKER_MEMORY_MB`, `BUILD_WORKER_CPUS`, `BUILD_TIMEOUT_SECONDS` | Build resource limits. |
| `MAX_BUILD_REPOSITORY_MB`, `MAX_BUILD_ARTIFACT_MB`, `MAX_BUILD_CACHE_MB` | Size limits. |
| `BUILD_ARTIFACT_DIR`, `MAX_ARTIFACT_STORAGE_MB`, `ARTIFACT_RETENTION_DAYS` | Immutable artifact storage. |
| `SIGNING_PROFILE_DIR` | Keystore storage (restricted permissions). Signing passwords are referenced by environment-variable *name* in each signing profile. |

Docker must be installed on the backend host for builds; the Docker Compose API container intentionally has no Docker socket.

## AI generation

| Variable | Purpose |
| --- | --- |
| `AI_MODE` | `mock` (default, no provider calls, English only) or `openai`. |
| `OPENAI_API_KEY`, `OPENAI_MODEL` | Provider credentials (backend only). |
| `AI_MAX_GENERATION_COST_USD`, `AI_MONTHLY_BUDGET_USD` | Per-generation ceiling and monthly budget. A workflow cost authorization is bound to this ceiling, the model, the commit and the input facts; changing any of them requires a new authorization. |
| `AI_TIMEOUT_SECONDS`, `AI_MAX_RETRIES`, `AI_*_PRICE_*`, `AI_MODEL_PRICING_JSON` | Provider behaviour and pricing. |

## Creative assets and capture

| Variable | Purpose |
| --- | --- |
| `CREATIVE_ASSET_DIR`, `MAX_CREATIVE_ASSET_STORAGE_MB`, `CREATIVE_FONT_PATH` | Asset storage and optional licensed font. |

Gameplay capture needs Android platform-tools (`adb`) on the backend host, an online disposable emulator (physical devices require explicit per-capture confirmation), a validated APK built from the release commit, and an inspected screenshot scenario.

## Google Play

| Variable | Purpose |
| --- | --- |
| `GOOGLE_PLAY_MODE` | `mock` (default, no network), `dry_run` or `live`. |
| `GOOGLE_PLAY_CREDENTIALS_FILE` | Protected service-account file path (backend only; never displayed). Application Default Credentials are the alternative. |
| `GOOGLE_PLAY_LIVE_TEST_PACKAGES` | Allowlist of packages permitted in live mode. |
| `GOOGLE_PLAY_REQUEST_TIMEOUT_SECONDS` | API timeout. |
| `GOOGLE_PLAY_ALLOW_PRODUCTION` | Remains `false`; production rollout is not supported. |

## Play Console browser assistance

| Variable | Purpose |
| --- | --- |
| `CONSOLE_BROWSER_LIVE_ENABLED` | `false` by default. Live mode also needs Playwright, an operator-approved browser binary, manual sign-in and per-plan approval. |
| `CONSOLE_BROWSER_PROFILE_DIR`, `CONSOLE_BROWSER_EVIDENCE_DIR`, `CONSOLE_BROWSER_TIMEOUT_SECONDS` | Profile and evidence storage. Profiles contain authentication state; protect them like credentials. |
| `CONSOLE_BROWSER_ALLOWED_RESOURCE_HOSTS`, `CONSOLE_BROWSER_ALLOWED_RESOURCE_SUFFIXES` | Reviewed Google-owned subresource hosts. Top-level navigation is always limited to Play Console and Google sign-in. |

## Orchestration

| Variable | Purpose |
| --- | --- |
| `ORCHESTRATION_STORAGE_DIR` | Simulated artifacts and manifests. |
| `ORCHESTRATION_MAX_ACTIVE_RUNS`, `ORCHESTRATION_MAX_CONCURRENT_STEPS`, `ORCHESTRATION_MAX_CONCURRENT_BUILDS`, `ORCHESTRATION_MAX_BROWSER_SESSIONS` | Concurrency limits (enforced with atomic resource slots). |
| `ORCHESTRATION_MIN_FREE_DISK_MB` | Steps pause when storage falls below this. |
| `ORCHESTRATION_STEP_LEASE_SECONDS`, `ORCHESTRATION_RUN_TIMEOUT_SECONDS` | Worker lease and run deadline. |

## Docker Compose

Compose keeps the database and every storage directory on the `playpublish-data` volume (`/data`). Leave storage paths unset in `.env` when using Compose, or point them under `/data`, so records and files persist together.
