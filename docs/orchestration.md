# Phase 9 workflow orchestration

The orchestrator coordinates the existing persistent services into deterministic release-preparation workflows. It does not reimplement analysis, builds, listings, creative assets, compliance, publishing or browser automation; each step calls the existing service function and stores only references (record IDs, SHA-256 checksums, commits) to the evidence those services hold.

The orchestrator never publishes, never performs a Google Play or Play Console mutation, and never converts a workflow-level approval into authorization for an external action.

![Release orchestration workspace](screenshots/phase9-orchestration-workspace.png)

## Architecture

| Layer | Location | Responsibility |
| --- | --- | --- |
| Agent registry | `backend/orchestration/registry.py` | Nine agent contracts: inputs, outputs, modes, capability checks, validation, approvals, cost estimates, retry policy, timeout, cancellation and recovery semantics. |
| Workflow templates | `backend/orchestration/templates.py` | Eight templates as induced subgraphs of one release DAG. Kahn's algorithm validates every graph (unknown step, self edge, duplicate, unknown agent, cycle). |
| Step handlers | `backend/orchestration/steps.py` | One idempotent handler per step, each delegating to an existing service. |
| Engine | `backend/orchestration/engine.py` | Persistent run/step state machine, atomic claims, leases, heartbeats, fencing, retries with backoff, polling of external jobs, invalidation, cancellation propagation, restart recovery. |
| API | `backend/orchestration/routes.py` | Runs, one-click Prepare Release, approval center, resources, evidence export. |
| Dashboard | `frontend/src/ui/OrchestrationWorkspace.tsx` | Prepare Release form, dependency graph, agent status, approvals, cost, logs, history, controls. |

Persistent state (migration `20261205_0012`): `orchestration_definitions` (immutable, fingerprinted template versions), `orchestration_runs` (immutable input snapshot and fingerprint, bound commit), `orchestration_steps`, `orchestration_step_dependencies`, `orchestration_agent_executions` (one row per attempt, so retries are explicit records), `orchestration_artifact_refs` (exact input/output references with validity), `orchestration_approval_requests`, `orchestration_events`, `orchestration_resource_locks`, `orchestration_cost_reservations` and `orchestration_checkpoints`.

Run states: `draft`, `queued`, `running`, `waiting_dependencies`, `waiting_developer_input`, `waiting_approval`, `blocked`, `completed`, `failed`, `cancelled`, `unknown_external_outcome`. Steps additionally use `waiting_external` (an existing service job is running) and `skipped` (optional step without capability).

## Release dependency graph

```
resolve_repository → resolve_commit → analyze_android
analyze_android → build_release → validate_artifacts → capture_gameplay (optional)
analyze_android → generate_listing → approve_listing
analyze_android + capture_gameplay → generate_creative_assets → approve_creative_assets
analyze_android + validate_artifacts → prepare_compliance → confirm_compliance
validate_artifacts + approve_listing + approve_creative_assets + confirm_compliance → qa_review
qa_review → assemble_release_manifest → developer_release_approval
developer_release_approval → publishing_dry_run
developer_release_approval + console_readiness → prepare_internal_testing
```

A step becomes `queued` only when every dependency is `completed` or `skipped` (an optional dependency may also have `failed`). Independent ready steps (for example `build_release` and `generate_listing`) can be executed concurrently by separate executor threads; the atomic claim guarantees each attempt runs once.

Templates: Analyze Android repository, Prepare Android release, Generate store listing, Generate creative assets, Prepare compliance declarations, Prepare complete release package, Perform local publishing dry run, Prepare internal testing release.

## Agents

| Agent | Delegates to | Approval boundaries it can request |
| --- | --- | --- |
| GitHub Repository Agent | repository validation, `GitHubClient.commit/commits` | — |
| Android Analyzer Agent | persistent analysis queue / static analyzer | — |
| Android Build and Signing Agent | `start_build`, isolated worker, independent validator | `release_signing` (signing profile's own production approval) |
| Store Listing and ASO Agent | `generate_store_listing`, shared AI budget service | `ai_generation_cost`, `store_listing` |
| Creative Asset Agent | `generate_creative_asset`, capture worker | `creative_asset` |
| Compliance Agent | `create_compliance_report`, compliance approval | `compliance_confirmation` |
| Quality Assurance Agent | read-only checks over existing records | `workflow_gate` (developer release review) |
| Google Play API Agent | `create_manifest`, `_fresh_manifest` | `external_api_mutation`, `edit_commit`, `manual_reconciliation` (all delegated) |
| Play Console Browser Agent | browser readiness and testing requirements (read-only) | `browser_action`, `manual_reconciliation` (delegated) |

`GET /api/v1/orchestration/agents?mode=local` returns the complete contract, including the live capability check for the chosen mode.

## Execution modes

- **simulated** — deterministic fixture repository analyzed by the real static analyzer; explicitly simulated, never-publishable artifacts; mock listing generation only; no network, GitHub, Docker, Google or paid AI request. Simulated analysis reports carry `simulated: true`, and the release-manifest builder rejects any simulated analysis or artifact in every mode. Simulated artifacts are never stored as `BuildArtifact` rows. The simulated "release manifest" is an orchestration record, never a `ReleaseManifest`.
- **local** — real repository acquisition, analysis, isolated builds, assets, compliance and publishing dry-run checks through the existing gates. No Google Play mutation is possible.
- **live_preparation** — local mode plus internal-testing preparation: a live-mode manifest and an operation plan. Every Google Play or Console mutation still requires its own fresh, operation-bound approval in the Publishing or Play Console workspace. Production tracks are rejected.

## Approval center

`GET /api/v1/applications/{id}/approvals` lists workflow approval requests and pending approvals that live in other services' boundaries (signing profiles awaiting production approval, browser plans awaiting approval or re-approval, unknown publishing/browser outcomes awaiting reconciliation).

Only two kinds can be decided in the approval center: `workflow_gate` (the developer's review of the complete package) and `ai_generation_cost` (authorization for one specific paid generation at a stated estimate). Each decision must cite the current subject fingerprint and acknowledge that it authorizes no external action. All other kinds are **delegated**: they are satisfied only when the owning service records its own independent approval (signing profile approval, checksum-bound listing/asset approval, compliance approval, per-operation publishing approval, per-plan browser approval, evidence-bound reconciliation). The decision endpoint refuses delegated requests.

## Failure recovery

- **Atomic claims and fencing:** a step is claimed with a conditional UPDATE on its state and lease generation. Results are written only if the generation and worker still match; superseded results are discarded and logged (`stale_result_discarded`).
- **Leases and heartbeats:** running steps hold a lease (`ORCHESTRATION_STEP_LEASE_SECONDS`) extended by a heartbeat thread.
- **Restart recovery:** expired leases are recovered on startup and every coordinator pass. Steps of agents that could perform an external mutation become `unknown_external_outcome`; others are requeued within their retry budget.
- **Bounded retries:** retryable failures (transient errors, 5xx) back off exponentially per the agent's policy; exhausted steps fail and can be retried manually. Unknown external outcomes are never retried automatically or manually.
- **Deadlines and cancellation:** runs have a deadline (`ORCHESTRATION_RUN_TIMEOUT_SECONDS`). Cancellation marks steps cancelled, releases resource slots and cost reservations, and propagates `cancel_requested` to running analysis and build jobs.
- **Checkpoints:** every step outcome writes a fingerprinted checkpoint of its inputs, outputs and external job reference.
- **Duplicate prevention:** `(application, idempotency key)` is unique and fingerprint-checked; only one active run per application and template is allowed (partial unique index); `(step, attempt)` is unique.
- **Dependency invalidation:** refreshing the source re-resolves the commit. A changed SHA invalidates every dependent step, marks their output references invalid and their approvals stale. Completed approval gates are rechecked on every pass; a listing, asset, compliance or release-package change invalidates that gate and everything downstream. Deterministic, content-addressed outputs (for example rendered assets) are reused when they still match, so their approvals are retained.

### Recovery procedures

1. **Step failed:** read the step error and execution history in the workspace, fix the cause, then use **Retry** on that step.
2. **Waiting for developer input:** the step lists missing inputs (for example `BUILD_WORKER_IMAGE`, a signing profile, compliance confirmations). Provide them in the owning workspace; the engine polls and resumes automatically.
3. **Unknown external outcome:** inspect Play Console, then reconcile through the Publishing or Play Console workspace with recorded evidence. The package lease stays blocked until then; the orchestrator never retries the operation.
4. **Upstream commit changed:** use **Refresh source**; review and re-approve the invalidated outputs.
5. **Worker crash:** restart the API; leases expire and steps are recovered automatically. In-flight external jobs continue in their own workers and are re-polled.

## Resources and cost

`GET /api/v1/orchestration/resources` reports AI budget (shared service), workflow estimated and reported AI cost, build queue and orchestration build slots, ADB and device leases, browser sessions, package locks, disk space and per-agent execution times. Limits: `ORCHESTRATION_MAX_ACTIVE_RUNS`, `ORCHESTRATION_MAX_CONCURRENT_STEPS`, `ORCHESTRATION_MAX_CONCURRENT_BUILDS`, `ORCHESTRATION_MAX_BROWSER_SESSIONS`, `ORCHESTRATION_MIN_FREE_DISK_MB`. Paid generation needs an explicit per-operation cost authorization and sufficient monthly budget before the existing generation endpoint (which performs the actual atomic reservation) is called.

## Phase 8 safety fixes delivered with Phase 9

- Every browser action rechecks live configuration, session and job deadlines, account identity, approval expiry and authorization sequence, manifest freshness, compliance approval and package lease.
- Every mutation verifies, on the live page, the signed-in Google account (from Google's own account control), the developer ID and the app ID/package, and pins that identity to the job.
- Resolving any intervention revokes the current authorization; resuming needs a fresh approval, and after manual authentication the account must be confirmed again.
- Screenshot redaction fails closed: any masking error, layout change or navigation during capture withholds the image. Authentication, sensitive and credential pages are never captured.
- Top-level navigation is limited to Play Console and Google sign-in; reviewed Google resource hosts are allowed; nothing modifies headers, injects scripts, masks automation or bypasses Google challenges.
- Identity is reported as `developer_confirmed` or `independently_verified` (or `observed_mismatch`).
- Package lease acquisition is atomic for API and browser workflows; a lease stays blocked if any earlier mutation is uncertain; reconciliation is available for all mutating browser workflows and releases the lock owned by the publishing edit job.

## Phase 10 changes

- **Simulated isolation**: applications are created as simulated or real. Simulated workflows run only for simulated applications (and vice versa); real repository, analysis, build and manifest services refuse simulated applications; simulated analysis reports are excluded from the default evidence of real listings, builds and compliance.
- **Cost authorization binding**: each paid generation needs an authorization bound to the exact commit, provider/model, fingerprint of the confirmed input facts and per-generation ceiling. Changing any of them, or invalidating the source, releases the old authorization and requests a new one; the approval endpoint rechecks the scope.
- **Job references**: every underlying analysis, build or capture job a step used is recorded permanently (`direction = "job"`) and remains visible after invalidation.
- **Cancellation reconciliation**: steps with running service jobs enter `cancelling`; the run is finalized and resource slots released only after those jobs stop (or a bounded slot expiry passes).
- **Fencing and concurrency**: result writes and lease recovery are conditional updates on the exact lease generation; the concurrency limit uses atomic step slots.
- **Gameplay capture**: with `gameplay_capture = required`, the capture step uses the existing capture worker with an explicitly selected APK (built from the release commit), online device and scenario, and pauses with an explicit list when any prerequisite is missing. Skipped capture claims no gameplay screenshots.
- **Release binding**: generated creative assets carry a `release_binding` (run and commit); manifests reject assets bound to another commit, and a new commit produces new asset versions that need approval. Manifests accept one approved listing version per locale for the same commit.

## Unresolved real-integration requirements

- No real Google authentication, Play Console session or Publishing API mutation has been performed.
- The resource-host allowlist and identity markers have only been exercised against local fixture pages, not the live Play Console UI.
- Real Android build acceptance remains skipped (no approved fixture/toolchain images).
- The OpenAI generation path is exercised only with fakes; no live provider call was made.
- Gameplay capture is skipped by the orchestrator; device-based capture still runs from the Creative assets workspace.
