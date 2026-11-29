# Progress

## Phase 1 — Foundation

Phase 1 is available on `main`. It introduced the FastAPI service, SQLite persistence, dashboard shell, and a mock preparation workflow. The mock workflow does not build/sign artifacts, contact Google Play, or publish.

## Phase 1.1 — Foundation Hardening

Phase 1.1 was reviewed and merged into `main` at `c0b8a2e` (PR #1). It added isolated test databases, Alembic migrations, PostgreSQL driver support, local authentication, atomic approvals, loopback defaults, strict GitHub URL validation, secret ignore rules, Ruff/CI, and ordered workflow steps.

## Phase 2 — GitHub Integration and Android Project Analyzer

### Implementation on `phase-2-github-android-analyzer` (not merged)

- Added backend-only GitHub REST authentication using `GITHUB_TOKEN`, fixed API host, redirects disabled, bounded request timeouts/retries, repository size and text limits, symlink/path traversal rejection, and automatically cleaned temporary workspaces.
- Added authenticated repository validation, metadata, branch and recent commit selection, analysis queue/status/report/history/retry endpoints, and exact commit SHA binding.
- Added durable repository connections, jobs, reports, evidence, dependency, permission, and compliance models and an additive Alembic migration. Startup recovers jobs left in `running` state.
- Added a static Android analyzer for Groovy/Kotlin Gradle DSL, manifests/resources, version catalogs, multi-module layouts, SDK/application/version data, permissions, dependency families, Compose, network indicators, signing prompts, and unknown data-collection status. It never executes Gradle, source code, hooks, or binaries.
- Added application workspace UI for repository connection, branch/commit selection, analysis progress, report/history, permissions, dependencies, and compliance evidence. Dashboard metrics now use API data.
- Added login throttling, rejection of conflicting workflow idempotency payloads, Compose CORS for `localhost` and `127.0.0.1`, PostgreSQL integration CI, and Docker Compose startup/API smoke CI.

### Actual repository source review

The connected GitHub account can access the private Android game `Animal-Sound-Safari`. Its `settings.gradle.kts`, `app/build.gradle.kts`, `app/src/main/AndroidManifest.xml`, `gradle/libs.versions.toml`, and `app/src/main/res/values/strings.xml` were inspected as source text (no build or Gradle execution). The inspected configuration declares Kotlin DSL, one `:app` module, application ID `com.prem.animalsoundsafari`, app name `Animal Sound Safari`, version name `2.0.0`, version code `2`, min SDK `24`, target SDK `34`, compile SDK `34`, Jetpack Compose, and no manifest permissions. The catalog contains AndroidX Compose/navigation dependencies. Firebase, ads, billing, and analytics are not declared in the inspected catalog/build file. This GitHub connector review validates actual repository content, but is not a live test of the application's private-repository API path.

### Validation and blockers

- `python -m pytest -q`: 29 passed, 1 skipped (PostgreSQL service-only test); one upstream Starlette/httpx deprecation warning.
- `python -m ruff check backend alembic` and Ruff format check: passed.
- `npm ci`: passed with zero reported vulnerabilities. `npm run build`: passed.
- `git diff --check`: passed.
- PostgreSQL integration test is configured to use a fresh PostgreSQL 16 CI service. It skips locally unless `TEST_POSTGRES_URL` is set.
- Docker is not installed locally, so local image/Compose execution is unavailable. CI builds both images and runs the Compose smoke checks.
- Neither a local `.env` nor a process `GITHUB_TOKEN` is configured. The application therefore cannot authenticate to private repositories in this local runtime. The connected GitHub tool can inspect the user's private source, but its token is not exposed to application code.
- GitHub Actions status and PR URL are pending branch push and pull request creation.

### Security boundaries

- GitHub tokens are not stored in application database records, API responses, frontend storage, logs, or AI/model context. Only a boolean token-configured indicator is exposed.
- Outbound requests target `https://api.github.com` only. Repository paths/refs are validated, redirects are disabled, and unsafe symlinks/paths are skipped.
- Analysis retrieves bounded text files only into an automatically cleaned temporary directory. It does not run repository scripts, Gradle, Git hooks, builds, or binaries.
- Reports are static evidence, not proof of runtime data practices or Google Play compliance. Inferred and unresolved values require human verification.
