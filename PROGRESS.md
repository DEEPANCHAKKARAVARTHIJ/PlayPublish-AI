# Progress

## Phase 11: security, reliability and optimization (`phase-11-security-reliability-optimization`)

Phase 10 merged through PR #15 at `7bc2589`; post-merge main CI run 47630178419 passed. No Google authentication, Play Console session, Publishing API mutation, real Android build, real gameplay capture or live OpenAI call was performed in Phase 11.

### Fixed security and reliability findings

**Authentication and secrets**
- The login rate limit was raceable and per-process. Attempts are now reserved atomically in the database before the password check, with client, account and device buckets and Retry-After.
- The bearer token lived in `sessionStorage`. It is replaced by HttpOnly cookie sessions with CSRF, Origin checks, expiry, rotation and revocation; API clients use separate revocable bearer tokens.
- Signing profiles could name any backend environment variable. They are now limited to the `PLAYPUBLISH_SIGNING_` namespace, administrator-bound per application, and run tools with a minimal environment.

**Application isolation**
- `Application.package_name` was never set, so every package guard passed. Package identity now comes from verified analysis, is immutable and exclusive, and guards fail on an unknown package.
- Simulated applications could configure live Google Play and Console sessions. They are now refused.
- Build and analysis retries skipped the simulated-application check.
- Artifact paths `""` and `.` resolved to the storage root.

**Publishing safety**
- An unknown mutation did not block later operations, including commit. It now blocks the edit and the package.
- Reconciling an uncertain `create_edit` left the edit slot wedged.
- Pre-request check failures were recorded as unknown outcomes.
- Edits from another manifest could be reused.

**Browser evidence**
- Screenshots could include embedded frames or a page reached by a sign-in redirect.
- Browser sessions could be orphaned at shutdown.
- Sign-in interruptions skipped the interrupted action.

**Required gameplay capture**
- A failed required capture satisfied its dependents.
- An empty capture waited forever.
- Retries re-read the dead job.
- QA did not require approved, unmodified, commit- and APK-bound screenshots.

**Workers**
- Analysis results were not fenced.
- Analysis and build reclaims were unbounded and reset the deadline.
- Worker loops and heartbeats died on transient errors.
- Reclaiming an expired job crashed on SQLite (naive/aware comparison in the claim UPDATE), affecting analysis, build and publishing workers.
- Retention deleted artifacts still referenced by release evidence.

**AI and API**
- A paid listing generation was not re-verified against its authorization at the provider call.
- Compliance AI facts were not redacted.
- The API had no security headers, host allowlist or body limits, and exposed its docs.

**Dashboard**
- Duplicate, stale approval controls in Creative Assets.
- Data from the previously selected application could render for one frame after switching.
- Activity search covered only the newest window of each source.

### Added

- Activity history with database-side filters, search and keyset cursor pagination; batched summaries and overview; migration `20261206_0015` indexes.
- Before/after measurements: `scripts/perf_dashboard.py`, results in `docs/performance/`.
- Maintenance CLI: backup, verify, restore, integrity, cleanup and reset-login-limits.
- `scripts/phase12_readiness.py` read-only readiness diagnostics.
- Supply-chain controls: hash-locked dependencies, digest-pinned images, a non-root API image, SHA-pinned actions and least-privilege CI.
- New CI jobs:
  - **security:** pip-audit, npm audit, bandit, gitleaks, Trivy and CycloneDX SBOMs.
  - **browser-acceptance:** Playwright Chromium fixture tests that fail rather than skip, plus the 15-stage dashboard journey.
- Documentation: security, threat model, backup and recovery, production readiness and the Phase 12 plan.

### Audit follow-up

- **AI cost:** a paid generation that fails at the provider now needs a fresh authorization and key.
- **Publishing:**
  - approvals are single use;
  - exact track snapshot in approval previews;
  - every approved listing locale must be in the manifest or explicitly excluded;
  - images upload in the approved order.
- **Browser:**
  - single-target `upload_artifact`;
  - live plans bound to developer and app IDs;
  - owner-only profile directories that fail closed.
- **Storage and builds:**
  - asset quota checks serialized;
  - build output re-measured after copying;
  - AAB verification errors return 409;
  - shared asset path checks;
  - no adoption of a build with another signer.
- **Validation:** local backend 287 passed, 13 skipped; Ruff clean.

### Validation (local)

- **Backend:** Python 3.13 with the locked dependencies (Pillow 13.0.0, pytest 9.2.0): 283 passed, 13 skipped. Skips: 10 PostgreSQL-only tests, 2 Windows symlink-privilege tests, and the gated real Android build. Ruff passed.
- **Frontend:** Vitest 34 passed (8 files); TypeScript and production build passed.
- **Browser journey:** 15 stages passed in Chromium with no browser errors, no unexpected HTTP errors and no request leaving the loopback interface. Screenshots are in `docs/screenshots/phase11/`.
- **Scans:**
  - pip-audit: 0 vulnerabilities (after the Pillow and pytest upgrades);
  - npm audit: 0;
  - bandit medium+: 0 open, 7 reviewed.

### Validation (GitHub Actions run 47658276371, all required jobs passed)

| Job | Result |
| --- | --- |
| backend | 282 passed, 14 skipped; Ruff passed; Docker builds passed |
| postgres | 10 PostgreSQL tests passed (migrations, login-limit races, worker claim races and fencing, lease and orchestration races) |
| frontend | 34 tests passed, build passed |
| browser-acceptance | 36 Chromium fixture/redaction/isolation tests passed, 1 PostgreSQL-only skip; the dashboard journey passed |
| security | pip-audit 0, npm audit 0, bandit 0, gitleaks no leaks, Trivy 0 fixable HIGH/CRITICAL, SBOMs uploaded |
| compose-smoke | Passed: cookie login, CSRF refusal, API token, CSP header, non-root API container |
| actionlint, required-checks | Passed |
| android-build-integration | Skipped: approved fixture and toolchain variables are not configured |

## Current main and Phase 10 status

Phase 9 merged into `main` through PR #14 at `56abdde` (main CI run 47540210121 passed: 191 backend tests passed, 7 skipped; frontend, PostgreSQL, Ruff, Actionlint, Docker builds and Compose smoke passed). Phase 10 is in progress on `phase-10-unified-publishing-dashboard`. No Google authentication, Play Console session, Publishing API mutation, real Android build, real gameplay capture or live OpenAI call has been performed.

### Phase 10 implementation

- Task 1 orchestration fixes: AI cost authorizations bound to commit, provider/model, confirmed-fact fingerprint and per-generation ceiling, with fresh authorization after any change or source invalidation; simulated applications (new `applications.simulated` flag, migration `20261205_0013`) fully isolated from real repository, analysis, build and manifest services; simulated reports excluded from default evidence for real listings, builds and compliance; underlying job references preserved across invalidation; cancellation waits for running jobs before releasing resource slots; conditional-update fencing for result writes and lease recovery; atomic step slots for the concurrency limit; gameplay capture through the existing capture worker with explicit APK/device/scenario and pausing on missing prerequisites; one approved listing per locale in release manifests; release-bound creative assets; public capture endpoint rejects worker-only fields.
- Dashboard APIs: overview metrics with navigation links, application summaries, environment readiness (not configured / configured / tested / independently verified, no secrets or key paths), searchable activity feed with sanitized JSON/text export.
- Unified dashboard: twelve-section shell with deep links, persistent application context, system/light/dark themes, responsive and keyboard-accessible layout; overview, application cards and workspaces, eight-step Prepare Release wizard, SVG workflow monitor, approval inbox, builds with validator results and signing profiles, listing review (counters, preview, comparison, localization editor), provenance-labelled asset gallery with release ordering, compliance checklist, publishing state machine, activity audit and settings. Earlier workspaces are reused inside the new pages.
- Fixed: publishing manifest form sent analysis job ids instead of report ids; oversized listing edits returned 500 instead of 422; asset approve button allowed duplicate submissions.

### Phase 10 validation status

- Local Python 3.13: backend 208 passed, 6 skipped (real Android build gate, Windows symlink privilege, four PostgreSQL-only tests); Ruff passed; Alembic head `20261205_0013`.
- Frontend: Vitest 29 passed (7 files); TypeScript and production build passed.
- Browser journey `frontend/e2e/dashboard_e2e.py` passed in operator-approved Chromium against the controlled fixture backend: sign-in, simulated application, wizard, workflow gates, listing approval, asset approval and ordering, compliance confirmation, approval inbox, completed dry run, publishing/builds/overview/activity/settings, light theme persistence and mobile navigation, with no browser errors and no unexpected HTTP errors. Nineteen real screenshots are in `docs/screenshots/phase10/`.
- GitHub Actions run 47629275776 on `cefc33e` passed backend tests/Ruff/Docker builds, Actionlint, PostgreSQL migration plus lease and orchestration claim-race tests, frontend tests/build, Compose smoke and required checks; Android build acceptance was skipped (approved inputs absent). The previous run (47628834357) failed only the PostgreSQL claim-race test, which started a simulated run for a real application that Phase 10 now correctly refuses; the test was corrected and the PostgreSQL job now annotates failures.

## Phase 9 — Autonomous agent orchestration (merged through PR #14)

### Phase 9 implementation

- Task 1 Phase 8 safety fixes: shared atomic package-lease service used by publishing and browser workflows; per-action live rechecks; observed Google account, developer ID and app/package identity verified and pinned before every mutation; intervention resolution revokes authorization and requires re-approval (and account re-confirmation after manual authentication); fail-closed screenshot redaction; authentication and credential pages are never captured; reviewed resource-host routing (top-level navigation limited to Play Console and Google sign-in, no header/script/challenge manipulation, blocked-request diagnostics); developer-confirmed vs independently verified identity; blocked leases kept after any uncertain mutation; reconciliation for every mutating browser workflow; publishing manual reconciliation now releases the lock owned by the create-edit job and stays blocked while sibling operations are uncertain. Also fixed: browser AAB upload argument errors, orphaned browser windows, health checks overriding close requests, dry-run re-approval conflicts, paused jobs never expiring, publishing/capture worker threads dying on errors, the capture worker's naive/aware datetime crash, and Windows tool resolution for signing ACLs.
- Orchestrator: nine-agent registry, eight DAG templates, persistent engine, unified approval center, one-click Prepare Release, resource/cost endpoint, evidence export and orchestration dashboard. Simulated mode uses a deterministic fixture repository analyzed by the real analyzer and explicitly simulated artifacts that can never enter a release manifest.
- Fixed a pre-existing Phase 4 defect found by the orchestrated workflow: store-listing profile building crashed on real analyzer reports (nested summary, list-valued dependencies).
- Docker Compose now keeps every storage path on the persistent `/data` volume. SQLite uses WAL and a busy timeout for concurrent workers. Dashboard mojibake fixed.

### Phase 9 validation status

- Local Python 3.13: backend 193 passed, 6 skipped (real Android build gate, Windows symlink privilege, and four PostgreSQL-only tests); Ruff passed; frontend Vitest 13 passed; production build passed; Alembic head `20261205_0012`; Phase 9 tables match their migration.
- Local browser-agent fixture: complete live-mode worker run in Playwright Chromium (operator-approved install) with request fulfilment from local fixture pages; identity verification, re-approval, redaction masking and resource blocking verified. Not a test of the real Play Console.
- Dashboard screenshots captured from the real backend and built dashboard: `docs/screenshots/`.
- GitHub Actions run 47539003477 on `a7410ba` passed backend tests/Ruff/Docker builds, Actionlint, PostgreSQL migration plus lease and orchestration claim-race tests, frontend tests/build, Compose smoke and required-check aggregation; Android build acceptance was skipped (approved inputs absent). The first branch run (47538016244) failed one parallel-execution test on Linux, which exposed a real engine defect: an executor that lost the claim race for the first ready step idled instead of claiming the next one. Fixed in `a7410ba`; backend failures are now also surfaced as CI annotations.

## Phase 8 — Play Console browser assistance (merged through PR #13)

### Phase 8 implementation

- Added conservative unknown outcomes for ambiguous Publishing API mutations and held package leases until release-specific developer reconciliation.
- Added persistent browser profile, browser session, browser job, structured attempt, page evidence, manual intervention, approval, reconciliation, and account testing status models with an additive Alembic migration.
- Added optional Playwright detection and visible persistent profiles. Authentication stays manual; credentials, OTPs and recovery codes are never requested from the user or stored in app records. Navigation and requests are restricted to Google Play Console and Google authentication origins.
- Added an allowlisted structured action plan, approval fingerprint, deadlines, cancellation, restart-to-unknown recovery, output redaction, evidence checksums, and browser/API package-lease coordination. MOCK and DRY RUN do not launch a browser or make Google requests; LIVE remains disabled unless explicitly enabled by backend configuration and still requires a verified account and per-plan approval.
- Added preparation paths for app registration, approved Phase 6 compliance evidence, approved listing and release artifacts, manual reconciliation evidence, and account-specific testing requirement tracking. Legal declarations, application creation, content ratings, and submissions require manual handling.
- Added an application Play Console workspace and a local simulated form fixture. The fixture is not a test of the real Play Console UI.
- Browser library and browser binaries are absent in the local environment. No browser or OS dependency was installed. Pillow is also unavailable under the active Python 3.15 environment; the Python 3.13 interpreter has the repository dependencies and is used for validations.

### Phase 8 validation status

- Local validation on Python 3.13: backend suite 135 passed, 5 skipped; Ruff passed; frontend tests 10 passed; `npm ci` completed with zero reported vulnerabilities; frontend production build passed; Alembic reports `20261205_0011` as the single head. The skip set includes gated integration tests and the optional Playwright fixture test because no approved browser binary is installed.
- Docker and Actionlint are unavailable on the local host. PostgreSQL integration requires its CI service. GitHub Actions validation remains pending on the feature branch.
- Live Play Console acceptance, Google account authentication, and live submissions have not been performed. Local fixture verification through an actual browser remains gated on an approved browser installation.

### Phase 7 implemented on the feature branch

- Added Android Publisher API v3 integration through official Google auth and API client libraries, with mock mode default and no credentials in the UI/API/database/logs.
- Added protected connection configuration, explicit connection-check approval, immutable release manifests, exact release/action approval fingerprints, durable publishing jobs/edit records, bundle/listing/image/track records, idempotency, worker leases, unknown-outcome recovery and sanitized audit export.
- Added action endpoints and a functional application Publishing workspace. Release assets are selected and exported by manifest. Phase 7 live mutations are restricted to a verified connection and the internal testing track; production rollout remains disabled.
- The audit follow-up binds short-lived approvals to the exact operation preview, immutable release evidence, execution mode, package, edit and authorized credential identity. Live calls recheck configuration, credential identity, evidence freshness and worker lease; package/principal and per-edit operation locks serialize mutations.
- Commit uses `ERROR_IF_IN_REVIEW` and holds changes for manual Console review. Track updates preserve existing releases; image uploads use an approved before/after append preview and never delete existing images. Uncertain external outcomes remain unknown and retain the package lock until reconciliation.
- Tightened compliance questionnaire/readiness checks, secret sanitization, policy reference versus retrieval timestamps, hosted-policy content matching, policy reapproval through immutable versions, and compliance approval freshness.
- Centralized AI monthly reservation, settlement, idempotency lookup and expired-reservation recovery. Added atomic immutable creative asset publication, persistent screenshot queue execution and unique device leases.
- No live Google Play credentials, approved test app, or internal track were supplied. All Publishing API behavior must be described as mock/fake-transport validation unless later verified with the user's explicit live test setup.

### Phase 7 validation status

- Latest local audit follow-up validation: `py -3.13 -m pytest -q` passed (119 passed, 4 skipped); `py -3.13 -m ruff check .` passed; frontend tests passed (9); `npm run build` passed. `git diff --check` passes when the Windows CRLF checkout is accounted for.
- GitHub Actions run #78 for PR #12 passed backend tests/Ruff, PostgreSQL integration, both Docker builds, frontend tests/build, Compose smoke, Actionlint, and required-check aggregation. Android build acceptance was skipped because its approved fixture/toolchain inputs were absent. Existing run #71 on PR #11 also passed the standard checks before this follow-up.
- The release-manifest flow requires real same-commit build, analysis, approved listing, approved compliance, signing profile, and optional assets; a populated real manifest has not been created.

## Phase 1 â€” Foundation

Phase 1 is available on `main`. It introduced the FastAPI service, SQLite persistence, dashboard shell, and a mock preparation workflow. The mock workflow does not build/sign artifacts, contact Google Play, or publish.

## Phase 1.1 â€” Foundation Hardening

Phase 1.1 was reviewed and merged into `main` at `c0b8a2e` (PR #1). It added isolated test databases, Alembic migrations, PostgreSQL driver support, local authentication, atomic approvals, loopback defaults, strict GitHub URL validation, secret ignore rules, Ruff/CI, and ordered workflow steps.

## Phase 2 â€” GitHub Integration and Android Project Analyzer

Phase 2 was reviewed and merged into `main` at `726bd5e` (PR #2). Its feature-branch CI passed backend and PostgreSQL tests, Ruff, frontend production build, Docker image builds, and Docker Compose smoke checks.

### Delivered capabilities

- Added backend-only GitHub REST authentication using `GITHUB_TOKEN`, fixed API host, redirects disabled, bounded request timeouts/retries, repository size and text limits, symlink/path traversal rejection, and automatically cleaned temporary workspaces.
- Added authenticated repository validation, metadata, branch and recent commit selection, analysis queue/status/report/history/retry endpoints, and exact commit SHA binding.
- Added durable repository connections, jobs, reports, evidence, dependency, permission, and compliance models and an additive Alembic migration. Startup recovers jobs left in `running` state.
- Added a static Android analyzer for Groovy/Kotlin Gradle DSL, manifests/resources, version catalogs, multi-module layouts, SDK/application/version data, permissions, dependency families, Compose, network indicators, signing prompts, and unknown data-collection status. It never executes Gradle, source code, hooks, or binaries.
- Added application workspace UI for repository connection, branch/commit selection, analysis progress, report/history, permissions, dependencies, and compliance evidence. Dashboard metrics now use API data.
- Added login throttling, rejection of conflicting workflow idempotency payloads, Compose CORS for `localhost` and `127.0.0.1`, PostgreSQL integration CI, and Docker Compose startup/API smoke CI.

### Actual repository source review

The connected GitHub account can access the private Android game `Animal-Sound-Safari`. Its `settings.gradle.kts`, `app/build.gradle.kts`, `app/src/main/AndroidManifest.xml`, `gradle/libs.versions.toml`, and `app/src/main/res/values/strings.xml` were inspected as source text (no build or Gradle execution). The inspected configuration declares Kotlin DSL, one `:app` module, application ID `com.prem.animalsoundsafari`, app name `Animal Sound Safari`, version name `2.0.0`, version code `2`, min SDK `24`, target SDK `34`, compile SDK `34`, Jetpack Compose, and no manifest permissions. The catalog contains AndroidX Compose/navigation dependencies. Firebase, ads, billing, and analytics are not declared in the inspected catalog/build file. This GitHub connector review validates actual repository content, but is not a live test of the application's private-repository API path.

### Validation and blockers

- `python -m pytest -q`: 30 passed, 1 skipped locally (PostgreSQL service-only test); one upstream Starlette/httpx deprecation warning.
- `python -m ruff check backend alembic` and Ruff format check: passed.
- `npm ci`: passed with zero reported vulnerabilities. `npm run build`: passed.
- `git diff --check`: passed.
- GitHub Actions on the feature branch passed the PostgreSQL integration test, backend tests, Ruff, both Docker image builds, frontend production build, and Docker Compose health/login smoke test.
- Docker is not installed locally, so Docker image and Compose validation was performed in GitHub Actions.
- Neither a local `.env` nor a process `GITHUB_TOKEN` is configured. The application therefore cannot authenticate to private repositories in this local runtime. The connected GitHub tool can inspect the user's private source, but its token is not exposed to application code.
- Phase 2 merge: [PR #2](https://github.com/DEEPANCHAKKARAVARTHIJ/PlayPublish-AI/pull/2).

## Phase 3 - Android Build Automation, Signing and AAB Validation

Phase 3 merged into `main` through PR #3 at `61fa849`. CI passed backend, PostgreSQL, Ruff, Docker image, frontend and Compose checks. It introduced isolated build jobs and a host-side signing boundary, but no actual APK/AAB was generated through the application; full artifact validation and app-specific signing controls remained audit findings.

## Phase 3.1 - Build Engine Validation and Hardening

Phase 3.1 merged into `main` through PR #4 at `290d436`. Its standard CI passed; the real Android integration job was skipped.

- Artifact paths now include application ID, build-job ID and SHA-256. Writes use atomic exclusive creation, downloads recheck the stored SHA-256, symlink traversal is rejected, a storage quota is enforced, and expired/orphan artifacts are cleaned at worker startup.
- Gradle dependency caches are scoped to the application and exact commit. Worker ownership is checked before terminal writes, source acquisition polls cancellation and deadlines, and artifact output is size-checked before transfer from the build container.
- Final APK/AAB validation now requires a separate trusted validator image mounted with only the artifact, no network, and a read-only root. Validator results cannot declare production readiness.
- Added app-specific signing profiles with bounded keystore import, explicit key-generation approval, alias/certificate fingerprint checks, backend environment-variable secret references, and a separate expected-certificate-bound production approval. Legacy global signing requests are disabled.
- Added an independent validator image implementation that uses bundletool, apksigner, jarsigner/keytool, apkanalyzer and zipalign to collect artifact metadata, permissions, ABIs/native libraries, signatures, fingerprints, alignment, size and SHA-256.
- Added a worker image wrapper and toolchain health checks that require an administrator-provisioned digest-pinned base. The project will not install SDK packages or accept SDK licenses.
- Added artifact, integrity, quota, symlink, invalid archive and Gradle task tests.
- Local validation: `python -m pytest -q` - 45 passed, 3 skipped; Ruff and Python compilation passed. The skips are the live Android integration (tooling/images not configured), PostgreSQL service test (CI-only), and Windows symlink privilege test. One existing Starlette/httpx deprecation warning remains.
- Initial PR CI found the validator script's missing executable bit; this was fixed. GitHub Actions run #30 then passed backend tests (46 passed, 2 skipped), Ruff, Docker image builds, PostgreSQL integration, frontend production build and Docker Compose smoke. The Android fixture integration job was skipped because the required repository variables are not configured.
- Still incomplete: signing and validator images have not been run against real artifacts. No Docker daemon, pre-provisioned Android SDK image, trusted validator image or `GITHUB_TOKEN` is configured locally. No actual fixture or private repository build has run. No software was installed and no SDK licenses were accepted.
- Phase 3.1 is merged, but real-build and signing acceptance are incomplete.

### Security boundaries

- GitHub tokens are not stored in application database records, API responses, frontend storage, logs, or AI/model context. Only a boolean token-configured indicator is exposed.
- Outbound requests target `https://api.github.com` only. Repository paths/refs are validated, redirects are disabled, and unsafe symlinks/paths are skipped.
- Analysis retrieves bounded text files only into an automatically cleaned temporary directory. It does not run repository scripts, Gradle, Git hooks, builds, or binaries.
- Reports are static evidence, not proof of runtime data practices or Google Play compliance. Inferred and unresolved values require human verification.

## Phase 3.1 integration fixes

The follow-up fixes local Docker image ID handling and environment precedence, adds restricted-network dependency cache preparation followed by offline builds, requires complete artifact identity/version/variant checks before production signing, and requires native ABI/AAB validation. It also adds manual workflow dispatch, an explicit passed/failed/skipped summary, reviewable APK/AAB and JSON evidence upload, and administrator-controlled toolchain provisioning with digest and lock-hash checks. PR #5 merged to `main` at `6f1a15e`.

- Live Android acceptance remains incomplete: Docker was unavailable and approved fixture/toolchain repository variables were not configured when checked. No software was installed and no SDK terms were accepted. The real build was skipped, not passed.

## Phase 4 - AI Store Listing and ASO Generator

Phase 4 merged to `main` through [PR #6](https://github.com/DEEPANCHAKKARAVARTHIJ/PlayPublish-AI/pull/6) at `0749d29`. It provides editable listing drafts and never publishes automatically. Android real-build acceptance remains incomplete.

The Phase 4 audit found six failed Actions runs and correctness gaps. Stabilization is underway on `phase-4-stabilization`:

- Fixed the unsupported job-level `runner.temp` context, enabled all-branch pushes, added actionlint and frontend tests, and added a required-check job that fails when any standard validation job is skipped or missing. The Android acceptance summary distinguishes `SKIPPED` from `PASSED`.
- Replaced arbitrary localization properties in the OpenAI response schema with a fixed typed locale model. Responses requests explicitly set `store=False`; provider model remains configurable and mock mode remains the default. No API key is configured locally, so the authorized live fixture generation was not made.
- Made profile writes preserve analyzer-verified facts, sanitized persisted analysis/profile fields, sent only changed dashboard fields, and restricted confirmed ads, purchases, and offline/network facts to typed values. Old confirmations are downgraded after a commit change.
- Added per-version immutable provenance for application, commit, report, confirmed facts, provider/model, prompt, locale, and canonical content checksum. Exports use the selected version. Regression coverage generates before and after a new analysis commit and exports both versions.
- Added generation idempotency keys, persisted reservation ownership/expiry/month, atomic reservation/settlement expressions, conservative settlement of abandoned generations, and per-model pricing overrides. Usage records flag provider-reported usage separately from estimates.
- Approval checks the exact saved content hash and current analysis/facts, requires warning acknowledgement, blocks dirty dashboard edits, and uses conditional updates to prevent edit/approval races. Approved versions remain immutable; a new-version action creates a separate editable version.
- Mock generation is English-only. Localized fields and supported locale identifiers are validated; category and tag output is explicitly treated as suggestions. Negative and contradictory confirmed feature values raise findings.
- Added frontend tests for profile saving/verified fact locking, editing/approval, export, and localization controls.

Local validation: `python -m pytest -q` passed (82 passed, 3 skipped); Ruff passed; `npm ci` passed with zero reported vulnerabilities; frontend tests passed (5); frontend production build passed; actionlint passed for `.github/workflows/ci.yml`; `git diff --check` passed. GitHub Actions run #43 and #45 passed actionlint, backend tests/Ruff, both Docker image builds, PostgreSQL integration, frontend tests/build, Compose smoke, and the required-check aggregator. The real Android integration job was explicitly skipped because approved fixture/toolchain variables are not configured; that is not a passing Android build test. No OpenAI API key is configured, so live generation remains unverified. No Google Play submission occurred. Phase 4 stabilization merged through [PR #7](https://github.com/DEEPANCHAKKARAVARTHIJ/PlayPublish-AI/pull/7) at `bdaf91c`.

## Phase 5 â€” Creative Assets Generator

Phase 5 merged into `main` through PR #8 at commit `920c40b`. Its GitHub Actions standard checks passed. The real Android build and live ADB capture remain unverified because the configured fixture, trusted worker images, APK and emulator were unavailable.

- Corrected the Phase 4 status to reflect PR #7 merge. Added Phase 4 follow-up protections: provider reservation ownership guards conditional completion/failure settlement, immutable profile/commit/report snapshots are captured before provider invocation, historical provenance defaults to unverified, listing versions allocate through an atomic database counter, and feature claims use typed feature values. API retry reservation is charged conservatively when provider usage is unknown.
- Added an Alembic migration for asset and capture workflow records and listing version/provenance fields.
- Added deterministic Pillow rendering for 512Ã—512 icons, 1024Ã—500 feature graphics, and phone/tablet/marketing image canvases with six selectable templates. Source uploads are kept distinct from generated decorated assets.
- Added bounded raster decoding, path-contained and quota-bounded SHA-256 artifact storage, verification on download, technical image checks, and checksum-bound approval. The dashboard supports source uploads, deterministic assets, scenario editing, explicit device/APK selection, gallery, downloads, approval, and ZIP export.
- Added bounded structured scenario actions, exact APK checksum/build ownership checks, validator-bound package identity, explicit ADB device targeting, package installation/path verification, real `screencap` capture, verification by UI hierarchy text, timeout, cooperative cancellation, process liveness checks, and cleanup of the fixed UI dump path. No arbitrary shell command can be submitted. A selected APK is not uninstalled, and unrelated apps are not changed.
- Emulator execution has not been live-tested here because no emulator/ADB device and trusted APK are configured. Animal Sound Safari scenario steps are not invented; game screens must be inspected on a real build first. Text margin/clipping checks and licensed multilingual font configuration remain limited. Generated design canvases are never labeled gameplay.
- Asset output shapes and limits follow [official Play Console preview asset requirements](https://support.google.com/googleplay/android-developer/answer/9866151?hl=en): Play icons use 512Ã—512 32-bit PNG up to 1 MiB, feature graphics use opaque 1024Ã—500 PNG/JPEG, and screenshots have bounded dimensions and ratios. Technical checks do not imply Play policy approval. No request was sent to Google Play.
- Local Python 3.13 validation: `py -3.13 -m pytest -q` passed 97 tests with 3 skips; Ruff passed; frontend Vitest passed 6 tests and `npm run build` passed; `git diff --check` passed. Migrations 0001â€“0007 are exercised by app startup tests. The three backend skips are the configured PostgreSQL integration, live Android build acceptance, and Windows-only symlink privilege case.
- PostgreSQL, Docker image/Compose validation, and actionlint could not run locally: `TEST_POSTGRES_URL`, Docker CLI, and actionlint are unavailable. They remain required in the feature branch Actions checks. No emulator or APK fixture is configured, so live capture was not run.
- Local generated design examples are under `artifacts/creative-assets/examples/`; these are deterministic design samples, not gameplay screenshots. No published Play assets or Google Play request was made.

## Phase 6 â€” Compliance and Privacy Policy Agent (merged through PR #10)

Phase 6 was based on merged Phase 5 main and merged into `main` through PR #10 at `8d4f022`. The Phase 5 revert PR #9 was closed without merging, so Phase 5 remains in `main`.

- Added persistent evidence-bound compliance reports, questionnaire records, policy source records, policy versions, confirmations, findings and approval records through Alembic migration `20261129_0008`.
- Added authenticated report creation/history/retrieval, evidence snapshots, Data Safety and SDK disclosure drafts, target audience and content rating forms, app access declarations, owner confirmation, privacy policy versioning, internal approval, URL checks and report exports.
- Readiness remains blocked on missing evidence, developer confirmations, audience review, questionnaire completeness, policy hosting and unknown data practices. No absence-based â€œno data collectedâ€ answer is generated.
- Policy sources currently recorded: [User Data and Data safety](https://support.google.com/googleplay/android-developer/answer/10144311?hl=en), [Data Safety form guidance](https://support.google.com/googleplay/android-developer/answer/10787469?hl=en), [Families Policies](https://support.google.com/googleplay/android-developer/answer/9893335?hl=en), [Target audience and app content](https://support.google.com/googleplay/android-developer/answer/9867159?hl=en), [Content rating requirements](https://support.google.com/googleplay/android-developer/answer/9859655?hl=en), [Prepare your app for review](https://support.google.com/googleplay/android-developer/answer/9859455?hl=en), and [App account deletion requirements](https://support.google.com/googleplay/android-developer/answer/13327111?hl=en). Retrieved 2026-11-29; these pages do not publish a version identifier, so the stored version field is unset.
- Protected policy URL checks require HTTPS, reject private/local DNS results, pin the connection to checked public IPs, retain TLS hostname validation, stop at redirects and limit time/body size.
- Target-app foreground verification is now required before each screenshot; identical screenshot bytes can retain separate capture provenance; actual gameplay captures can be source layers for marketing assets.
- Validation so far: compliance-focused backend tests passed 4; compliance + creative asset suites passed 16; prior store listing suite passed 29; targeted Ruff check passed before the latest changes. Full suite, frontend test/build, PostgreSQL, Docker/Compose and actionlint are still pending.
- Added mock and structured OpenAI recommendation modes that receive only confirmed facts, filter unsupported model fact-key citations, use existing idempotency and cost/monthly usage accounting, and persist output as explicitly inferred suggestions. The fake-provider test passed; live OpenAI use remains unverified without a configured API key. Durable background capture worker/recovery, device-exclusive locks, release-specific store asset export and actual Animal Sound Safari evidence remain open.
- No compliance facts have yet been generated from a live Android repository during Phase 6, and no Google Play request was made.

