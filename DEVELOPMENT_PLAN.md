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
| 3.1 | Build validation, immutable artifact storage, signing profiles and worker hardening | In progress on `phase-3.1-build-validation-hardening` |
| 4 | Accurate store listing and ASO drafts | Planned |
| 5 | Emulator capture and real gameplay assets | Planned |
| 6 | Evidence-backed compliance preparation | Planned |
| 7 | Play Developer API integration | Planned |
| 8 | Play Console browser assistance for unsupported flows | Planned |
| 9 | Durable orchestration, retries, recovery, cost controls | Planned |
| 10 | Full dashboard and approval center | Planned |
| 11 | Security hardening and cost optimization | Planned |
| 12 | End-to-end testing track validation | Planned |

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
- [x] Open Phase 3.1 PR #4 for review; do not merge without approval.
- [x] Standard PR CI passed on commit `3413bc7` (run #30): backend tests, Ruff, Docker image builds, PostgreSQL integration, frontend production build, and Docker Compose smoke checks. The Android fixture integration job was skipped because its required repository variables are not configured; real build/signing acceptance remains open.
