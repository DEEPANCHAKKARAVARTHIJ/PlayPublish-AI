# Development plan

## Product architecture

PlayPublish AI is a local-first control plane for preparing Android releases. FastAPI exposes versioned endpoints; SQLAlchemy stores applications, durable workflow runs, individual steps, approval checkpoints, and audit events in SQLite. PostgreSQL can be selected through `DATABASE_URL`. A React/TypeScript dashboard consumes the API. Background execution will be introduced as a persistent worker that claims stored workflow steps, records retries and checkpoints, and resumes unfinished work after restart. External integrations remain isolated behind adapters and must not expose secrets to model context.

### Trust and release boundaries

- Repository contents, build output, webpages, and generated model text are untrusted inputs.
- Build commands will run in a constrained worker with explicit allowed operations and resource limits.
- Credentials stay in local environment/secret storage and are redacted from logs.
- A draft/edit or test-track operation can be prepared through the Developer API where supported. Production submission, legal agreements, uncertain declarations, and irreversible actions require an explicit approval record.
- AI findings must retain evidence and confidence; unknown compliance facts remain unknown.

### Google Play API boundary (verified 2026-11-29)

The Publishing API documents Android App Bundle uploads, track/release updates (including staged rollouts and release notes), localized store text, and listing graphics/screenshots, using transactional edits. This applies to an existing Play app; Google says an initial APK must already have been uploaded through Play Console before API edit workflows are available. The API cannot fill legal publishing consents, and app creation/setup and certain declarations need Console interaction. The human approval center will gate committing a release for review or production.

Sources: [Publishing API overview](https://developers.google.com/android-publisher), [Edits workflow and limitations](https://developers.google.com/android-publisher/edits/), [REST API reference](https://developers.google.com/android-publisher/api-ref/rest), [new personal account testing requirements](https://support.google.com/googleplay/android-developer/answer/14151465?hl=en).

## Phases

| Phase | Scope | Status |
| --- | --- | --- |
| 1 | Architecture, backend foundation, persistence, dashboard shell, local development, workflow model, CI, mock publishing path | Available on `main` |
| 1.1 | Test isolation, migrations, authentication, atomic workflow transitions, local-only defaults, URL/security hardening, CI validation | Merged to `main` at `c0b8a2e` (PR #1) |
| 2 | GitHub integration and evidence-backed Android project analysis | Merged to `main` at `726bd5e` (PR #2) |
| 3 | Isolated Android builds, signing boundary, AAB validation | Merged to `main` at `61fa849` (PR #3); real build acceptance remains unverified |
| 3.1 | Build validation, immutable artifact storage, signing profiles and worker hardening | Merged to `main` at `290d436` (PR #4); live Android build acceptance is still unverified |
| 3.1 follow-up | Fix Android integration defects and make real acceptance manually runnable | Merged to `main` at `6f1a15e` (PR #5); live acceptance remains unverified |
| 4 | Evidence-backed AI store listing and ASO drafts | Merged to `main` through PR #6 at `0749d29`; stabilization in progress on `phase-4-stabilization` |
| 4 stabilization | CI and Phase 4 correctness/security fixes | Merged to `main` at `bdaf91c` (PR #7) |
| 5 | Emulator capture and creative assets | Merged through PR #8; screenshot execution now uses a persistent capture queue and exclusive device leases on Phase 7 |
| 6 | Evidence-backed compliance preparation | Merged through PR #10 at `8d4f022`; live OpenAI provider call remains unverified |
| 7 | Play Developer API integration | Merged to `main` at `0befd64` through PR #12; mock/fake transport covered, no live credentials or test application verified |
| 8 | Play Console browser assistance for unsupported flows | Merged to `main` at `6bda81c` through PR #13; Phase 9 adds targeted safety fixes |
| 9 | Autonomous agent orchestration: agent registry, DAG workflows, persistent engine, approval center, recovery, resource and cost controls | Merged to `main` at `56abdde` through PR #14 |
| 10 | Unified publishing dashboard, approval inbox, environment readiness, activity audit, orchestration fixes | Merged to `main` at `7bc2589` through PR #15 |
| 11 | Security, reliability and performance hardening for internal-testing acceptance | In progress on `phase-11-security-reliability-optimization` |
| 12 | Real Android and internal-testing-track acceptance ([plan](docs/phase12-acceptance-plan.md)) | Planned |

## Phase 7 acceptance targets

- [x] Add Google Android Publisher API v3 adapter backed by official Google auth/client libraries; mock remains the default and performs no network requests.
- [x] Persist Google Play connection metadata, immutable release manifests, approval fingerprints, publishing jobs, edit sessions, upload/sync/snapshot/attempt records, and sanitized audit events through an additive Alembic migration.
- [x] Add action-specific backend approvals, internal-only rollout boundary, idempotency conflict detection, persistent worker leases, unknown-outcome recovery, and explicit mock/dry-run/live states.
- [x] Add a per-application Publishing workspace for connection state, evidence selection, release manifests, approvals, job progress/history, and audit export.
- [x] Harden compliance evidence fingerprints, questionnaire validation, hosted privacy-policy verification, shared AI budget reservation/settlement/recovery helpers, atomic asset writes, release-specific asset exports, and exclusive screenshot-device leases.
- [ ] Verify Google Play live reads and mutations with explicit access to a test application and approved internal track.
- [ ] Verify a real independently validated, upload-certificate-matched AAB through live internal testing.
- [x] Phase 7 PR #11 Actions run #71 passed Actionlint, backend/Ruff, PostgreSQL integration, Docker builds, frontend tests/build, Compose smoke and the required-check aggregator; Android build acceptance was skipped because fixture/toolchain inputs were not configured. PR #11 merged at `6aa62c6`.
- [x] Audit follow-up adds credential-bound expiring approvals, exact-operation previews, guarded API requests, package/principal locks, worker lease fencing, edit state checks, image append previews, and conservative unknown-outcome reconciliation.
- [x] Audit follow-up validation: Python 3.13 pytest 119 passed / 4 skipped, Ruff passed, frontend tests 9 passed, and production build passed. GitHub Actions run #78 for PR #12 passed backend tests/Ruff, PostgreSQL integration, Docker builds, frontend tests/build, Compose smoke, Actionlint, and required-check aggregation. Android build acceptance was skipped because fixture/toolchain inputs were absent.

## Phase 11 acceptance targets

- [x] Authentication: atomic, database-shared login reservations before password checks; client, account and device buckets; `Retry-After`; trusted-proxy handling; identical errors; lockout protection and recovery.
- [x] Sessions: HttpOnly cookie sessions with CSRF, Origin allowlist, idle and absolute expiry, rotation, logout and logout-all; separate revocable bearer tokens for non-browser clients; dashboard holds no token.
- [x] Signing secrets: `PLAYPUBLISH_SIGNING_` namespace, administrator bindings per application, minimal subprocess environment, credential status diagnostics.
- [x] Isolation: package identity from verified analysis; strict package guards; simulated applications kept out of live Google Play and Console paths; path segment hardening; streamed large-file hashing and exports.
- [x] Publishing: uncertain mutations block the edit and package; manifest-bound edits; reconciliation frees edit slots; pre-request failures are definite.
- [x] Browser: withheld evidence on embedded frames and redirects; worker-owned shutdown of sessions; sign-in interruptions re-run the action.
- [x] Required gameplay capture: mandatory, verified, approved, commit/APK-bound and retryable with a fresh job.
- [x] Workers: fenced analysis results, bounded reclaims with original deadlines, resilient loops and heartbeats, SQLite reclaim crash fixed, protected retention; multi-worker tests on SQLite and PostgreSQL.
- [x] AI: paid-call scope re-verified at invocation; compliance facts redacted.
- [x] Web: security headers, CSP, trusted hosts, body limits, credentialed CORS for explicit origins, opt-in API docs.
- [x] Database: backup/verify/restore/integrity/cleanup CLI with restore tests; retention rules documented.
- [x] Performance: measured before and after; database-side activity search, filters and cursor pagination; batched summaries and overview; indexes.
- [x] Dashboard: one approval control per asset; stale responses never shown after application switching; cursor-based activity.
- [x] Supply chain: hash-locked Python dependencies, Pillow/pytest advisories resolved, digest-pinned images, non-root API image, SHA-pinned actions, least-privilege CI, dependency/secret/static/container scans and SBOMs.
- [x] Browser acceptance job in CI (Chromium fixture tests that fail rather than skip, plus the dashboard journey).
- [x] Phase 12 readiness diagnostics and acceptance plan.
- [ ] Live acceptance (Phase 12): real Android build/signing, device capture, live OpenAI, Google sign-in and internal-track publishing.

## Phase 10 acceptance targets

- [x] Phase 9 merged to `main` at `56abdde` (PR #14; main CI run 47540210121 passed).
- [x] Task 1 orchestration fixes: cost authorization bound to commit, model, input fingerprint and ceiling; fresh authorization after invalidation; simulated application isolation; simulated evidence excluded from real services; preserved job references; cancellation reconciliation before slot release; conditional fencing and atomic concurrency slots; capture worker integration with explicit prerequisites; multi-locale manifests; release-bound assets; regression tests.
- [x] Unified dashboard with twelve sections, deep links, themes, responsive layout, keyboard navigation, loading/empty/error states and explicit approval boundaries over existing services.
- [x] Overview, applications, Prepare Release wizard, workflow monitor, approval inbox, builds, listings, assets, compliance, publishing state machine, settings readiness and activity audit.
- [x] Frontend unit/component tests and a browser journey against a controlled backend fixture; desktop and mobile screenshots of the actual dashboard.
- [x] GitHub Actions run 47629275776 passed actionlint, backend/Ruff/Docker builds, PostgreSQL concurrency, frontend tests/build, Compose smoke and required checks; Android acceptance skipped.
- [ ] Live acceptance: real Android build/signing, real gameplay capture, live OpenAI generation, real Google authentication and Play Console session, and live Google Play publishing remain unverified.

## Phase 9 acceptance targets

- [x] Phase 8 merged to `main` at `6bda81c` through PR #13; Phase 9 starts from that state.
- [x] Task 1 safety fixes: per-action rechecks (live gate, account, approval expiry and authorization sequence, manifest, compliance, session deadline, package lease); observed account/developer/app/package identity before every mutation; re-approval after interventions; fail-closed redaction; no capture of authentication pages; reviewed resource-host policy without bypassing Google protections; developer-confirmed vs independently verified identity; blocked leases preserved after any uncertain mutation; atomic API/browser lease acquisition and concurrency tests.
- [x] Complete local browser-agent fixture run with an operator-approved Playwright Chromium binary (offline request fulfilment; not evidence of live Console compatibility).
- [x] Persistent orchestration models and additive migration `20261205_0012`; nine registered agents; eight validated DAG templates; deterministic engine with atomic claims, leases, heartbeats, fencing, bounded retries, deadlines, cancellation propagation, restart recovery, checkpoints and dependency invalidation.
- [x] Unified approval center that never converts workflow approval into external authorization; one-click Prepare Release; resource and cost endpoint; orchestration dashboard distinguishing simulated from actual execution.
- [x] Deterministic mocked end-to-end workflow including restart midway, agent failure and retry, upstream commit change invalidating downstream approvals, export, and proof that simulated artifacts never become publishing records.
- [x] Backend, frontend, Ruff, production build, and Alembic single-head validation locally.
- [x] GitHub Actions run 47539003477 passed actionlint, backend/Ruff/Docker builds, PostgreSQL concurrency, frontend tests/build, Compose smoke and required checks; Android acceptance skipped.
- [ ] Live acceptance: real Google authentication and Console session, Publishing API internal track, real Android build/signing, live OpenAI generation and device capture remain unverified.

## Phase 8 acceptance targets

- [x] Phase 7 PR #12 was merged to `main` at `0befd64`; Phase 8 starts from that state without recreating earlier work.
- [x] Add conservative unknown-outcome handling for Google Play mutations, shared package leases, and a release-manifest-bound manual reconciliation endpoint.
- [x] Add persistent browser profile/session/job/action/evidence/approval/intervention/reconciliation/testing models with an additive Alembic migration.
- [x] Add optional visible Playwright runtime detection, strict action schemas, approved-origin checks, human auth/MFA intervention, redacted evidence capture, job deadlines/cancel/restart recovery, and backend live-mode gates.
- [x] Add application-registration preparation, Phase 6 compliance snapshot binding, approved listing/artifact binding, and conditional testing-requirement tracking. Legal declarations and final application creation are never submitted automatically.
- [x] Add a Play Console browser assistance workspace and a local simulated Console form fixture.
- [ ] Validate optional Playwright execution against the local fixture when an approved browser binary is available.
- [ ] Validate a real authorized Google account and Console workflow; no live Console session or submission has been performed.
- [ ] Validate all GitHub Actions checks and complete Phase 8 pull request review.
- Local Phase 8 validation: backend 135 passed / 5 skipped, Ruff passed, frontend 10 passed, `npm ci` and production build passed. PostgreSQL, Docker, Actionlint and CI validation remain pending on GitHub Actions; local Playwright execution was skipped because browser binaries are not installed.

## Phase 1 acceptance

- [x] Versioned FastAPI service and health endpoint
- [x] SQLAlchemy persistence models for applications, runs, steps, approvals, and audit events
- [x] Idempotent mock workflow and human approval checkpoint
- [x] React/TypeScript responsive dashboard shell with app registration
- [x] Local environment template, Docker Compose, and CI workflow
- [x] Pytest workflow coverage
- [x] Confirm dependency install, run backend tests/lint, and build the frontend
- [x] Phase 1 is available on `main` at commit `0fef206`

## Phase 1.1 acceptance

- [x] Tests construct an app with a private temporary database; no destructive operations touch the configured application database
- [x] Alembic initial migration creates new schemas and adopts the Phase 1 schema while preserving existing rows
- [x] Psycopg 3 driver configured for PostgreSQL URLs
- [x] Local password authentication, signed expiring bearer tokens, and protected API routes
- [x] Approval identity comes from the authenticated token; approval transitions use conditional atomic updates
- [x] Concurrent workflow starts are protected by an application-scoped unique idempotency constraint
- [x] Local API and frontend defaults bind to loopback; Compose published ports bind to loopback
- [x] GitHub URL input is restricted to canonical HTTPS repository URLs
- [x] Git and Docker ignore rules exclude credentials, signing material, databases, and private artifacts
- [x] CI runs tests, Ruff, `npm ci`, frontend build, and Docker builds
- [x] Workflow steps have explicit persisted order
- [x] Phase 1.1 PR #1 merged into `main` at commit `c0b8a2e`.

## Phase 2 acceptance tracking

- [x] Add persistent GitHub connection, analysis job/report, evidence, dependency, permission, and compliance storage.
- [x] Add fixed-host GitHub REST access, bounded source acquisition, safe temporary workspaces, and static-only inspection.
- [x] Add evidence-backed Android analysis for Gradle Groovy/Kotlin DSL, manifests, resources, version catalogs, and multi-module projects.
- [x] Add authenticated repository, branch/commit, analysis progress/report/history endpoints and dashboard workspace.
- [ ] Verify live private application access using `GITHUB_TOKEN`; no local token is configured on this machine.
- [x] PostgreSQL integration and Docker Compose smoke checks passed in GitHub Actions.
- [x] Phase 2 was merged in PR #2 at `726bd5e`.

## Phase 3 acceptance tracking

- [x] Create the feature branch from merged Phase 2 at `726bd5e`.
- [x] Add module-aware Android application/library/root classification, flavor-aware evidence, comment-aware evidence, centralized secret detection/redaction, and analyzer-version cache bypass.
- [x] Add GitHub GET caching and bounded rate-limit retries; add analysis worker leases, heartbeat, cancellation, and deadlines.
- [x] Detect host Android build tools, versions, compatibility, resources, and configured Docker worker image without installing software or accepting SDK licenses.
- [x] Add exact-commit source acquisition and a resource-limited Docker build worker with bounded workspaces, scoped persistent Gradle cache, cancellation/deadlines, log redaction, artifact hashes, and build error categories.
- [x] Add APK/AAB generation endpoints, legacy host-side signing boundary, structural artifact checks, artifact download, and build history. Full tool-based validation and app-specific signing profiles were audit gaps and are being addressed in Phase 3.1.
- [x] Run the backend suite, Ruff, Python compilation, and frontend production build locally.
- [x] Phase 3 PR CI passed backend tests, Ruff, Docker image builds, PostgreSQL integration, frontend build, and Compose smoke checks.
- [ ] Verify private repository acquisition with a read-only `GITHUB_TOKEN`; this machine has no configured token.
- [ ] Run a real Android build against a configured Docker image; Docker and Android SDK tooling are unavailable on this machine.

## Phase 3.1 acceptance tracking

- [x] Create `phase-3.1-build-validation-hardening` from Phase 3 merge `61fa849`.
- [x] Store artifacts under immutable application/job/SHA-256 paths, prevent overwrites and symlink traversal, enforce a global storage quota, verify downloads, and clean expired/orphan files.
- [x] Scope persistent Gradle cache by application and exact commit; enforce worker ownership before terminal state writes; poll cancellation during Git source acquisition; cap worker output before copying to the host.
- [x] Require an independent, source-free trusted validator container for final APK/AAB validation; validator results cannot declare production readiness.
- [x] Add a digest-pinned pre-provisioned worker-image wrapper and toolchain health checks without installing SDK packages or accepting licenses.
- [x] Add app-specific signing profiles, bounded keystore import, a separate authenticated key-generation approval, alias and certificate verification, backend-only secret references, test-only keys, and explicit expected-certificate-bound production approval. Legacy global signing is rejected by build requests.
- [ ] Verify keystore import, signing, APK/AAB signatures and expected-certificate matching with a disposable key in the real Android fixture build.
- [ ] Supply approved worker and validator images, run an actual fixture APK and AAB build, and validate source-streaming/cancellation end to end. Docker, SDK and configured images are not available locally.
- [ ] Run the private Animal Sound Safari build if a read-only repository token and approved build environment are available.
- [x] Phase 3.1 PR #4 merged at `290d436`; targeted integration follow-up PR #5 merged at `6f1a15e`.
- [x] Standard CI passed for Phase 3.1. The real Android fixture job was skipped because repository variables were not configured; actual APK/AAB signing acceptance remains open.

### Phase 3.1 integration-fixes acceptance tracking

- [x] Start from the Phase 3.1 merge `290d436`; accept both local Docker `sha256:<id>` values and registry digest references.
- [x] Ensure inherited image environment clearing cannot override trusted worker home/cache/Android paths; rerun builds offline after optional restricted-network cache preparation.
- [x] Add administrator-run toolchain wrapper provisioning with pinned base digest, toolchain lock hashing, exact version checks, and final image identity recording. No software is installed or SDK license accepted by this application.
- [x] Validate required app ID/version metadata, variant identity and native-library/AAB compatibility before signing; production signing requires matching exact-commit analysis metadata.
- [x] Make real Android acceptance manually runnable, emit explicit passed/failed/skipped summary, and retain generated APK/AAB plus JSON evidence without credentials.
- [ ] Run the live Android integration job using approved fixture/image variables; none are configured in the current environment.
- [x] Targeted integration-fixes [PR #5](https://github.com/DEEPANCHAKKARAVARTHIJ/PlayPublish-AI/pull/5) merged into `main` at `6f1a15e`.

## Phase 4 stabilization tracking

- [x] Add structured OpenAI output, explicit mock mode, configurable usage/cost limits, timeouts/retries, secret sanitization, and privacy-bounded prompts.
- [x] Persist evidence-backed game profiles, listing drafts/versions, localization, generation usage/cost, validation findings, and approval state.
- [x] Implement deterministic metadata checks; keep generated text editable until human approval.
- [x] Add the Store Listings dashboard, fact editor, character counters, validation warnings, history, approval, and local JSON export.
- [x] Run the backend suite (82 passed, 3 skipped), Ruff, actionlint, frontend tests (5 passed), npm ci, and frontend production build locally.
- [x] Add an explicit actionlint job, all-branch push trigger, frontend tests, and a required-checks aggregator that rejects skipped or missing standard jobs.
- [x] Replace the job-level `runner.temp` context in Android integration with step-level artifact configuration; preserve explicit skipped status for gated real Android acceptance.
- [x] Bind each version to immutable commit/report/facts/provider/model/prompt/locale/checksum provenance and export from that version.
- [x] Add generation idempotency, owned expiring cost reservations, conservative recovery, provider usage status, and model-specific price overrides.
- [x] Prevent edits from overwriting verified facts, persist only edited dashboard fields, and use typed confirmed values for ads/IAP/network availability.
- [x] Bind approval to saved content hash and current source/facts, require warning acknowledgement, prevent edit/approval races, and create a new immutable version for revisions.
- [x] Keep mock listing output English-only and mark categories/tags as suggestions.
- [x] Add frontend tests for profile edits, verified fact locking, dirty state/approval, export, and localization options.
- [x] GitHub Actions run #43 passed actionlint, backend tests/Ruff, PostgreSQL, both Docker image builds, frontend tests/build, Compose smoke, and the required-check aggregator.
- [ ] Run configured Android acceptance; the fixture/toolchain inputs are still gated and not configured.
- [ ] Live OpenAI API call; `OPENAI_API_KEY` is not configured, and automated tests use an isolated fake provider.
- [x] Phase 4 was merged through [PR #6](https://github.com/DEEPANCHAKKARAVARTHIJ/PlayPublish-AI/pull/6) at `0749d29`.
- [x] Phase 4 stabilization was merged through [PR #7](https://github.com/DEEPANCHAKKARAVARTHIJ/PlayPublish-AI/pull/7) at `bdaf91c`; GitHub Actions standard checks passed.
- [ ] Real Android build acceptance and live OpenAI generation remain unverified.

## Phase 5 creative assets

- [x] Start the feature branch from Phase 4 stabilization merge `bdaf91c`.
- [x] Add an additive migration for emulator profiles, scenario definitions, capture jobs, templates, generation jobs, immutable asset versions, validation findings, and checksum-bound approvals.
- [x] Add deterministic Pillow icon, feature graphic, phone/tablet canvases, and captioned marketing graphics using six local templates; no paid image service is called.
- [x] Add bounded image decoding, accepted-format checks, size/dimension limits, SHA-256 storage, path containment, integrity-checked download, and immutable approval checks.
- [x] Add asset upload/generation/history/download/approval endpoints and a Creative Assets application workspace.
- [x] Keep uploaded source images separate from generated marketing graphics; generated canvases are not represented as actual gameplay captures.
- [x] Detect ADB availability and enumerate connected devices with explicit selection metadata.
- [x] Enumerate ADB devices, sort emulator candidates first, and require explicit device and APK selection. Physical devices require a separate confirmation; capture never uninstalls an app.
- [x] Add structured bounded launch/wait/tap/swipe/back/screen-verification/capture scenarios, persisted capture state, execution deadlines, cooperative cancellation, screenshot gallery, tablet canvases, and ZIP export of checksum-approved assets.
- [x] Validate APK SHA-256 and build ownership, use the trusted validator's exact application ID, install only that package, verify its installed package path, and bind each actual capture to APK SHA, commit, device profile, and scenario.
- [ ] Run live ADB installation, capture, crash/navigation, cancellation and safe-cleanup acceptance. This machine has no configured Android emulator or trusted APK.
- [ ] Prepare Animal Sound Safari scenarios only after actual APK screens can be inspected; required screen existence cannot be verified in this environment.
- [ ] Improve heuristic text clipping/safe-margin validation and verify localized rendering with appropriately licensed multilingual fonts. No font files are bundled.
- Google Play asset sizing is validated against [official Play Console preview asset requirements](https://support.google.com/googleplay/android-developer/answer/9866151?hl=en): icon 512Ã—512 PNG (1 MiB limit), feature graphic 1024Ã—500, and technical validation is not policy approval.
- [x] Local validation: backend 97 passed / 3 skipped; Ruff; frontend 6 passed; frontend production build; migration startup tests; `git diff --check`.
- [ ] PostgreSQL, Docker image/Compose, and actionlint checks are pending feature-branch GitHub Actions; those tools/services are not configured locally.
- [ ] Live emulator/Animal Sound Safari acceptance remains pending a trusted APK and connected emulator. No gameplay screenshots were fabricated.

## Phase 6 compliance preparation (merged through PR #10)

- [x] Branch starts from merged main `920c40b` after the user confirmed Phase 5 should be retained and closed the revert PR.
- [x] Add versioned compliance reports bound to the app, latest analyzed commit/report, optional build-artifact SHA-256, owner facts and evidence snapshot.
- [x] Add persistence for policy sources, Data Safety, target audience, content rating, app access, SDK disclosures, policy versions, confirmations, findings, snapshots and internal approvals.
- [x] Add evidence-first readiness states and preserve unknown data practices; a missing SDK/network indicator never generates a "no data collected" answer.
- [x] Add editable privacy policy drafts, placeholders for unconfirmed developer/data practices, safe URL reachability checks, and JSON/Markdown/plain-text/HTML report exports.
- [x] Add target audience, child-directed/mixed audience, content-rating, advertising, app access/login, reviewer guidance, account lifecycle and other declaration draft fields. Animal Sound Safari requires explicit owner age confirmation.
- [x] Add compliance workspace with evidence, questionnaires, developer confirmations, privacy policy versions, readiness gaps and official policy references.
- [x] Reject credentials in compliance questionnaire and confirmation payloads; internal approval is session-derived and bound to evidence fingerprint.
- [x] Protect external policy URL checking with HTTPS-only URLs, public DNS address validation, pinned public-IP connections, TLS hostname verification, no redirects, bounded timeouts and 1 MB response limits.
- [x] Ensure gameplay capture only occurs when Android activity inspection confirms the target application is foreground; allow verified gameplay capture as a marketing design source; retain separate records for identical capture bytes.
- [x] Finish durable background capture workers, device-level capture leases, recovery, and release-specific asset approval/export.
- [x] Add mock and structured OpenAI recommendation modes. Only owner-confirmed facts are sent, citations must reference supplied fact keys, AI text stays inferred/unverified, idempotency is enforced, and existing generation budget reservations and usage tables are reused.
- [ ] Verify a live OpenAI compliance call with an approved API key. Current provider tests use a fake client and no live key was configured.
- [x] Phase 6 standard GitHub Actions checks passed before merge; Phase 7 CI remains pending on its feature branch.
- [ ] Test one real Android game analysis and persist a representative compliance report; no local/live owner-source credentials or APK acceptance has been supplied in this turn.
- [x] Phase 6 merged through PR #10 at `8d4f022`; no Google Play requests or submissions were made.

