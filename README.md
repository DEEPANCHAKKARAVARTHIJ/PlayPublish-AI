# PlayPublish AI

Local-first workspace for preparing Android game releases for Google Play. Phase 10 (unified publishing dashboard) merged into `main` through PR #15 at `7bc2589`. Phase 11 (security, reliability and performance hardening for internal-testing acceptance) is in development on `phase-11-security-reliability-optimization`. Real Android builds, real gameplay captures, live OpenAI generation and live Google Play publishing remain unverified; no Google authentication, Play Console session or publishing mutation has been performed. Nothing in the application publishes automatically.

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
uvicorn backend.main:app --host 127.0.0.1 --port 8000 --reload --no-proxy-headers
```

In another terminal:

```powershell
cd frontend
npm ci
npm run dev
```

Open `http://localhost:5173`; use the same host name as the API. Sign-in creates an HttpOnly cookie session with CSRF protection. Sessions expire after 30 minutes idle or 12 hours in total. Failed sign-ins are rate limited in the database. Non-browser clients use `POST /api/v1/auth/token`. `/api/v1/health` is public. Interactive API docs are off unless `EXPOSE_API_DOCS=true`, which serves them at `/api/docs`. See [docs/security.md](docs/security.md).

SQLite at `playpublish.db` is the default. For PostgreSQL, set `DATABASE_URL`, for example `postgresql+psycopg://user:password@localhost:5432/playpublish`. Alembic upgrades run at startup and preserve existing application data. Downgrading the initial/analysis schemas is disabled to prevent destructive data loss.

The API starts a database-backed analysis worker. Queued jobs and reports persist across restarts; a job left in `running` state is requeued during startup. Each repository commit has a bounded three-job retry limit.

Phase 3 also adds a database-backed Android build queue. Configure `BUILD_WORKER_IMAGE` with a trusted, pre-provisioned Android build image and `BUILD_VALIDATOR_IMAGE` with the separate trusted validation image described in [build-worker/README.md](build-worker/README.md). The application does not pull images or install SDK packages. The worker uses disabled networking by default, a read-only container root, CPU/memory/process limits, no host mounts or Docker socket, and a cache scoped to the exact application and commit. Gradle receives no GitHub or signing credentials. For builds requiring downloads, administrators must provision a dedicated deny-by-default Docker network with explicitly allowed artifact endpoints and configure `BUILD_WORKER_NETWORK=restricted:<network-name>`; unrestricted bridge networking is not supported.

Artifact storage uses immutable app/job/checksum paths, download-time SHA-256 verification, a configurable quota and retention cleanup. ZIP structure checks alone are not sufficient validation: final APK/AAB validation requires the independent trusted validator image. Signing profiles are app-specific: import a keystore or explicitly approve generation, configure backend-only password environment references, compare the certificate fingerprint, then separately approve production signing against the expected upload certificate. Test-only keys are always marked ineligible for publishing. The legacy global signing settings are no longer accepted by build requests.

The Docker Compose API image intentionally has no Docker CLI/socket mount, so it can report the build environment but cannot launch build containers. To use builds, run the backend on a trusted host that has Docker installed and can access the pre-provisioned worker image. This keeps the Docker control socket away from the application and repository build process.

## Phase 11 security and operations

- **Security:**
  - [docs/security.md](docs/security.md): controls, sessions, signing secrets, supply chain and recommended branch protection.
  - [docs/threat-model.md](docs/threat-model.md): assets, trust boundaries and threats.
- **Operations:** [docs/backup-and-recovery.md](docs/backup-and-recovery.md) covers `python -m backend.maintenance backup|verify|restore|integrity|cleanup|reset-login-limits`.
- **Readiness:**
  - [docs/production-readiness.md](docs/production-readiness.md): what is verified, scan results and accepted risks.
  - [docs/phase12-acceptance-plan.md](docs/phase12-acceptance-plan.md) and `python scripts/phase12_readiness.py`: read-only readiness diagnostics for real Android acceptance.
- **Performance:** [docs/performance/README.md](docs/performance/README.md) has before/after measurements, reproducible with `python scripts/perf_dashboard.py`.
- **Dependencies:** pinned with hashes in `requirements/*.lock`. The container and CI install with `pip install --require-hashes -r requirements/runtime.lock` (or `dev.lock`).

## Docker Compose

Set `APP_PASSWORD`, `APP_AUTH_SECRET`, and optionally `GITHUB_TOKEN` in `.env`, then run:

```powershell
docker compose up --build
```

Dashboard: `http://localhost:8080`. API: `http://localhost:8000`. Published ports bind to loopback. The API container runs as UID 10001. If a `playpublish-data` volume was created by an earlier image, fix its ownership once with `docker compose run --rm --user root api chown -R 10001:10001 /data`.

## Connect and analyze a repository

1. Sign in and add an application with `https://github.com/owner/repository`.
2. Select **Open** to validate access and load repository metadata and branches.
3. Choose a branch and one of its recent commits, then select **Analyze project**.
4. Inspect job progress, commit SHA, project metadata, permissions, dependencies, compliance findings, and analysis history.

The authenticated API exposes repository validation/metadata/branches/commits and analysis start/status/history/report/retry endpoints under `/api/v1/applications/{application_id}`. The exact analyzed SHA is stored with the report.

## Store listing drafts

The application workspace includes a **Store listings** page. It builds a game profile from the latest static analysis and lets the signed-in user review and confirm facts. Only verified or explicitly user-confirmed facts are sent to the model. Inferred and unknown facts are displayed but withheld. The model receives a compact allowlisted JSON summary; repository source, repository URLs, GitHub tokens, signing information, and other credentials are excluded.

`AI_MODE=mock` is the default and makes no provider calls; mock copy supports English locales only. For live generation, set `AI_MODE=openai`, `OPENAI_API_KEY`, and `OPENAI_MODEL` in an untracked `.env`. The API key remains backend-only and Responses storage is explicitly disabled. Configure timeouts/retries with `AI_TIMEOUT_SECONDS` and `AI_MAX_RETRIES`. `AI_MAX_GENERATION_COST_USD` and `AI_MONTHLY_BUDGET_USD` enforce per-generation limits and atomic monthly reservations. Set model-specific prices in `AI_MODEL_PRICING_JSON` (JSON map from model name to `input` and `output` USD per million tokens); the generic input/output settings are fallbacks. Usage records distinguish provider-reported usage from conservative estimates, and interrupted reservations expire and are settled conservatively. Generation accepts `Idempotency-Key` so retrying the same request returns its existing version.

## Unified publishing dashboard (Phase 10)

The dashboard is a single application with twelve sections (Overview, Applications, Workflows, Builds, Store Listings, Creative Assets, Compliance, Publishing, Play Console, Approvals, Activity and Audit, Settings), deep links, persistent application context, light/dark/system themes and responsive layouts. Every value comes from the existing backend services; there are no mock screens. Highlights:

- **Prepare Release wizard**: eight guided steps that show missing prerequisites and estimated AI cost before starting the persistent workflow.
- **Workflow monitor**: SVG dependency graph with live steps, attempts, durations, waiting inputs, preserved service-job references, outputs, approvals and invalidations; retry, cancel and refresh-source.
- **Approval inbox**: exact scope, fingerprint, evidence and consequence for every approval; no approve-all; sensitive approvals stay with their owning service and are labelled as distinct from Google Play decisions.
- **Builds, listings, assets, compliance and publishing workspaces** with validator results, character counters and previews, provenance-labelled assets, a compliance checklist, and a publishing state machine with no production-rollout control.
- **Settings** shows environment readiness (not configured / configured / tested / independently verified) without secret values or key paths; **Activity and Audit** exports sanitized JSON or text.

Simulated applications are a distinct kind: they run only simulated workflows, are refused by real repository, build and publishing services, and their evidence never becomes default evidence for real applications. Paid AI authorizations are bound to the exact commit, model, input facts and cost ceiling. See [docs/dashboard.md](docs/dashboard.md), [docs/user-setup-guide.md](docs/user-setup-guide.md) and [docs/environment-configuration.md](docs/environment-configuration.md).

## Release orchestration (Phase 9)

Open an application and choose **Prepare Release**. Select the commit, build configuration, signing profile, listing languages, creative template, compliance profile, testing track (internal only) and execution mode. The persistent orchestrator then runs the safe local steps automatically and pauses with an explicit list of missing inputs when credentials, evidence, signing approval or compliance confirmations are needed. It never publishes.

- **Agents:** GitHub Repository, Android Analyzer, Android Build and Signing, Store Listing and ASO, Creative Asset, Compliance, Quality Assurance, Google Play API and Play Console Browser agents. Each wraps an existing service and exposes inputs, outputs, modes, capability checks, validation, approvals, cost estimates, retry policy, timeout, cancellation and recovery semantics (`GET /api/v1/orchestration/agents`).
- **Workflows:** analyze repository, prepare Android release, generate store listing, generate creative assets, prepare compliance declarations, prepare complete release package, local publishing dry run, and internal testing preparation. Each is a validated DAG bound to one application and one exact commit.
- **Modes:** `simulated` (deterministic fixture evidence and explicitly simulated, never-publishable artifacts; no network or paid requests), `local` (real local operations and dry-run checks; no Google mutation), `live_preparation` (prepares, never executes, an internal-testing release).
- **Approval center:** workflow approvals never authorize external actions. Signing, listing, asset, compliance, browser, Publishing API, edit commit and reconciliation approvals stay in their own existing endpoints; only the developer release-package review and per-operation AI cost authorization are decided in the center.
- **Recovery:** atomic claims, leases, heartbeats, fencing, bounded retries with backoff, deadlines, cancellation propagation, restart recovery, checkpoints, duplicate prevention, and invalidation of downstream outputs and approvals when the source commit or approved evidence changes. Unknown external outcomes are never retried.

See [docs/orchestration.md](docs/orchestration.md) for architecture, agent responsibilities, approval gates and recovery procedures. Phase 9 also hardens the Play Console browser agent (per-action rechecks, observed account/app/package identity before every mutation, re-approval after interventions, fail-closed redaction, no capture of authentication pages, atomic package leases).

## Play Console browser assistance (Phase 8)

The Play Console workspace prepares structured, evidence-bound workflows. Mock and dry-run modes make no Google requests. Live mode is disabled by default and requires an explicitly enabled backend, a visible browser session, manually completed Google authentication, verified account identity, and a short-lived approval bound to the exact action plan. Application creation, legal declarations, ratings and final submissions are not automated. Page text is treated as untrusted, and browser evidence is redacted before persistence.

Playwright is an optional Python extra: `python -m pip install -e '.[dev,browser]'`. This only installs the Python library. Browser binaries and operating-system dependencies are separate and are never installed by the application; configure them only after operator approval. The local Play Console fixture is for tests and is not evidence of actual Google Play Console compatibility. Private browser profiles contain authentication state and must be protected like credentials.

Each immutable listing version snapshots its application, source commit, analysis report, confirmed facts, provider/model, prompt version, locale, and content checksum. Exports use the selected version's snapshot. Verified analyzer facts cannot be replaced through profile edits; when the analyzed commit changes, user confirmations must be made again. Approval revalidates against current facts, binds to the saved checksum, and requires acknowledgement of warnings. Approved content stays immutable; create a new version to revise it. Approval never publishes. Category and tag values are suggestions, not verified Play taxonomy. Current metadata limits are title 30, short description 80, and full description 4,000 characters. See [Google Play metadata setup](https://support.google.com/googleplay/android-developer/answer/9859152), [metadata policy](https://support.google.com/googleplay/android-developer/answer/9898842), and [category and tag guidance](https://support.google.com/googleplay/android-developer/answer/9859673).

An evidence-bounded Animal Sound Safari draft is included at [docs/examples/animal-sound-safari-listing-draft.json](docs/examples/animal-sound-safari-listing-draft.json). It uses reviewed app name, package, and gameplay facts; unresolved or conflicting details remain explicitly unknown.

The GitHub client sends requests only to the fixed `api.github.com` host, disables redirects, validates repository paths and refs, applies timeouts and bounded retries, and rejects repositories above the configured limit (`MAX_REPOSITORY_SIZE_MB`, default 250). Static acquisition reads bounded text files into a temporary workspace that is cleaned automatically. Gradle Groovy/Kotlin DSL, manifests/resources, version catalogs, Kotlin/Java and multi-module layouts are inspected without executing repository code. Symlinks, traversal paths, binaries, scripts, hooks, and Gradle are not executed. Missing or unresolved values are marked unknown. Findings retain a source path, evidence, confidence, verification status, and recommendation.

Static analysis cannot prove runtime behavior, complete data collection, SDK provider practices, or legal compliance. Inferred and unknown findings require human review before Play Console declarations.

## Creative assets (Phase 5)

Open an application and select **Creative assets** to create local PNG icons, feature graphics, and marketing layouts from six deterministic templates. You can upload a user-provided image, keep it as a separate original, and use it as a source layer. Generated artwork and actual ADB captures carry separate provenance. Assets are stored immutably by SHA-256, checked on download, can be approved against that checksum, and can only be exported as a ZIP through a release manifest that selects the exact approved assets for one package and commit.

ADB readiness lists connected devices, with emulator candidates first. Screenshot scenarios accept only bounded structured actions; select a validated APK and a device explicitly before capture. A persistent capture worker checks that the target app is foregrounded before each gameplay screenshot and holds an exclusive expiring lease for the selected device. Actual screenshots have distinct capture provenance even when their bytes match another capture, and can be selected as source artwork for a marketing layout. Capture installs only the selected APK package and never uninstalls apps. Execution requires ADB, a verified APK, a connected device and a scenario. Generated canvases are not gameplay screenshots. Technical image checks do not indicate Google Play policy approval. See the current [Play Console preview asset requirements](https://support.google.com/googleplay/android-developer/answer/9866151?hl=en).

## Compliance preparation (Phase 6, merged through PR #10)

Open an application and choose **Compliance** to create a report bound to a static analysis commit and, optionally, a build artifact checksum. The workspace keeps evidence separate from owner confirmations and strongly typed questionnaire drafts, leaves undetected data practices unknown, and flags Animal Sound Safari's target audience for explicit owner review. It creates versioned privacy policy drafts with visible missing-information placeholders and supports Markdown, HTML, text and JSON report exports. Public URL checks require HTTPS, resolve and connect only to public IP addresses, do not follow redirects, and cap response reads at 1 MB. Official Play policy sources are recorded as references unless the hosted policy content has actually been fetched and compared; a publication date is not represented as a retrieval timestamp.

Compliance preparation is not a legal determination or Google Play approval. Static analysis cannot establish runtime behavior or complete SDK data practices. The privacy policy generator is deterministic. Optional structured OpenAI suggestions use only sanitized developer-confirmed facts and shared generation budget controls; generated text remains unverified and cannot become a declaration automatically. The provider path is tested with a fake provider, not a live API key.

## Google Play Publishing workspace (Phase 7)

The application workspace includes a **Google Play publishing** page. It configures mock, dry-run, or backend-only live connection metadata; prepares an immutable release manifest from a verified AAB, analysis, approved listing, approved assets, and approved compliance report; previews exact listing, image-order, track, and commit changes; and records short-lived approvals bound to that preview, manifest, mode, operation payload, edit, and authorized Google principal. The worker persists each result and the audit endpoint exports a sanitized history. Unsupported initial Play Console application registration, legal declarations, and sending an edit for review remain manual/browser-assisted operations.

`GOOGLE_PLAY_MODE=mock` is the default. Mock mode does not load Google credentials or make network requests. Dry-run mode applies the same local evidence checks and does not mutate external state. Live mode requires operator-provisioned `GOOGLE_PLAY_MODE=live`, a package in `GOOGLE_PLAY_LIVE_TEST_PACKAGES`, an approved connection test, and either the explicitly selected protected service-account file reference or Application Default Credentials. The selected credential reference determines the credential source. The principal identity is hashed for approval binding; tokens, credential files and secret paths are never returned to the browser. Never put service-account JSON or private keys in the repository, committed `.env` files, frontend storage, prompts, logs, or exported reports. Phase 7 does not create Cloud resources, invite service accounts, grant Console access, or enable production rollout. Live validation is limited to the internal testing track and every mutation requires a fresh exact-operation approval.

The release workflow is `PREPARED → APPROVED → EDIT_CREATED → BUNDLE_UPLOADED → REQUIRED_LISTINGS_SYNCHRONIZED → REQUIRED_ASSETS_SYNCHRONIZED → TRACK_ASSIGNED → EDIT_VALIDATED → COMMIT_AUTHORIZED → EDIT_COMMITTED → EXTERNAL_STATE_RECONCILED`. Optional images must be explicitly included or excluded in the immutable manifest. Every later edit mutation invalidates the previous validation. The live worker also rechecks evidence, the selected principal, the internal track, job lease and operation approval immediately before API requests. Jobs for the same Play package and Google principal share an exclusive database lock. Network outcomes that cannot be established safely stay `unknown` and require reconciliation; they are never automatically retried.

The commit operation uses `changesInReviewBehavior=ERROR_IF_IN_REVIEW` and `changesNotSentForReview=true`; it does not cancel an existing review and leaves review submission as a manual Console action. Google warns that a commit can submit unrelated Console changes already ready for review, so a separate owner confirmation is required. If an API readback cannot establish all external state, the workflow remains blocked/unknown for manual review. See Google's [concurrency considerations](https://developers.google.com/android-publisher/concurrency-considerations), [`edits.commit`](https://developers.google.com/android-publisher/api-ref/rest/v3/edits/commit), and [`edits.validate`](https://developers.google.com/android-publisher/api-ref/rest/v3/edits/validate).

The adapter uses Android Publisher API v3 for connection diagnostics; edit creation/deletion/validation/commit; bundle history and upload; localized listings; image listing and upload; track discovery and updates; and read-only track-release reconciliation. Edit validation is not Google review approval. A committed edit is not proof of review submission, tester availability, or production publication. This branch has passed full mock and fake-transport lifecycle checks, but no live credentials or approved test application were available, so no real Google Play operation has been verified. Track releases can be read back outside an edit; the API provides no safe post-commit listing readback that avoids creating another edit. In that case, reconciliation reports the track evidence and keeps the overall state unknown for manual Console review. See [Google Play setup](https://developers.google.com/android-publisher/getting_started), [API reference](https://developers.google.com/android-publisher/api-ref/rest), [bundle upload](https://developers.google.com/android-publisher/api-ref/rest/v3/edits.bundles/upload), and [image upload](https://developers.google.com/android-publisher/api-ref/rest/v3/edits.images/upload).

Illustrative manifest shape (placeholder values only; it is not a validated release):

```json
{
  "package_name": "<verified Android application ID>",
  "commit_sha": "<40-character source commit>",
  "analysis_report_id": "<same-commit analysis report>",
  "artifact_sha256": "<independently checked AAB SHA-256>",
  "version_code": "<bundletool-verified integer>",
  "version_name": "<bundletool-verified value>",
  "expected_upload_certificate_sha256": "<approved upload certificate fingerprint>",
  "listing_version_id": "<locally approved same-commit listing>",
  "approved_creative_assets": [],
  "compliance_report_id": "<current approved same-commit compliance report>",
  "track": "internal",
  "intended_status": "draft",
  "fingerprint": "<canonical release SHA-256>"
}
```

## Validation

```powershell
python -m pip install -e ".[dev]"
python -m pytest
python -m ruff check backend alembic
cd frontend
npm ci
npm test
npm run build
cd ..
python frontend/e2e/dashboard_e2e.py   # optional: needs an approved Playwright Chromium
```

CI runs actionlint, backend tests and Ruff, PostgreSQL 16 migration/API integration plus package-lease and orchestration claim concurrency tests, frontend tests and production build, Docker image builds, and Docker Compose startup/dashboard/health/login smoke checks. A required-checks job fails if any standard job is missing, skipped, or failed. Phase 7 PR #12 is merged at `0befd64`; its Actions run #78 passed standard checks. The real Android acceptance job was skipped because approved fixture/toolchain inputs are not configured. Phase 8 merged at `6bda81c` (main run 47531817811 passed). The local Chromium browser-agent fixture test (`backend/tests/test_console_browser_fixture.py`) runs when an approved Playwright Chromium binary is installed and is skipped otherwise; real Console acceptance has not run. The separately gated Android acceptance summary reports `SKIPPED` when fixture/toolchain inputs are absent; that result is not a passing real-build test. To run PostgreSQL integration locally, set `TEST_POSTGRES_URL` to a disposable test database. Tests use isolated databases and do not alter the configured application database.

The real Android build acceptance job can be run manually with GitHub Actions `workflow_dispatch`; it requires approved repository variables `ANDROID_FIXTURE_REPOSITORY`, `ANDROID_FIXTURE_COMMIT_SHA`, `ANDROID_TOOLCHAIN_IMAGE`, and `ANDROID_VALIDATOR_BASE`. The administrator-provisioned toolchain workflow is described in [build-worker/README.md](build-worker/README.md). CI checks pinned image digests, builds wrappers, and exercises live GitHub acquisition plus actual APK/AAB builds at the selected immutable commit. Machine-readable reports and APK/AAB artifacts are retained for review without keys or credentials. The job is skipped if its approved inputs are absent; this repository has not yet recorded a successful real build run.

## Security and release boundary

- GitHub credentials remain in backend environment configuration; tokens are not stored in database records, API responses, browser storage, logs, or model context.
- Repository source is untrusted text. Static analysis never runs source code, Gradle, Git commands/hooks, or repository binaries.
- Local API and Vite defaults bind to loopback. Compose host ports also bind to loopback.
- The existing mock publishing workflow does not upload or publish anything. Production submission and legal/uncertain declarations require human review.

See [DEVELOPMENT_PLAN.md](DEVELOPMENT_PLAN.md) for phase scope and [PROGRESS.md](PROGRESS.md) for merged phase status and build acceptance limits.

