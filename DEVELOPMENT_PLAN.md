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
| 1 | Architecture, backend foundation, persistence, dashboard shell, local development, workflow model, CI, mock publishing path | Implemented locally; remote PR pending |
| 2 | GitHub integration and evidence-backed Android project analysis | Planned |
| 3 | Isolated Android builds, signing boundary, AAB validation | Planned |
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
- [ ] Publish branch and pull request (requires remote repository)
