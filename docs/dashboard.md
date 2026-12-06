# Dashboard

The Phase 10 dashboard is a single React/TypeScript application (`frontend/src/app`, `frontend/src/pages`) over the existing backend services and orchestration engine. It contains no mock screens and no duplicated business logic: every value comes from an API, and every state change goes through an existing endpoint with its own safety gate.

## Architecture

| Part | Location | Notes |
| --- | --- | --- |
| Shell, sign-in, routing | `app/App.tsx`, `app/router.ts` | Hash routes with deep links, e.g. `#/workflows/<run-id>?app=<application-id>`. The selected application is kept in the URL and in local storage. |
| API client | `app/api.ts` | HttpOnly cookie session (`credentials: 'include'`); the CSRF token is held only in memory and sent on state-changing requests; nothing is stored in web storage. A 401 returns to sign-in with a notice. Validation errors are shown readably. `useResource` tags data with the dependencies it was loaded for, so after an application switch the previous application's data is never rendered, not even for one frame. |
| Theme | `app/theme.ts`, `app/design.css` | System, light and dark themes on CSS tokens; preference persisted and synchronized between controls; applied before first paint. |
| Shared components | `app/ui.tsx` | Status and mode badges, cards, loading/empty/error states, boundary notes, metrics, key/value lists. |
| Embedded workspaces | `ui/*.tsx`, `ui/legacy.css` | Phase 4–8 workspaces are reused inside the new pages; their styles are scoped under `.legacy` and mapped to theme tokens. |

Accessibility: semantic landmarks, skip link, labelled controls, `aria-current` navigation, keyboard-operable graph nodes, visible focus rings, reduced-motion support and responsive layouts down to 320 px.

## Navigation

| Section | Content |
| --- | --- |
| Overview | Applications, active/completed workflows, artifacts awaiting validation, pending approvals, compliance blockers, publishing readiness, AI usage, worker health, browser/device availability, recent activity. Every metric links to its records. |
| Applications | Cards with the approved icon, repository, package, current commit, version and per-stage status; simulated applications are visually distinct. Detail workspace with repository validation and analysis. |
| Workflows | Execution history and the workflow monitor: SVG dependency graph, active steps, durations, attempts, waiting inputs, missing evidence, preserved service-job references, outputs, approvals, invalidations, recovery state; retry, cancel, refresh-source and export. Polls every 3 seconds. |
| Prepare Release | Eight-step wizard that shows missing prerequisites and estimated cost before starting a persistent workflow. Never publishes. |
| Builds | Queue and history, exact commit, worker heartbeat, sanitized logs, APK/AAB artifacts, checksums, signing certificate, independent validator results, native libraries, publishing eligibility, secure download, signing profiles. Real Android acceptance is shown as unverified. |
| Store Listings | Listing versions per locale, character counters (30/80/4000), Play-style preview, existing-versus-proposed comparison, localization editor, validation findings, plus the generation and approval workspace. |
| Creative Assets | Gallery with provenance labels (actual gameplay screenshot, user artwork, generated marketing graphic — generated canvases are never presented as gameplay), release binding filter, ordered release selection used by the Publishing manifest form, plus generation and capture tools. |
| Compliance | Checklist derived strictly from server readiness findings, missing confirmations, contradictions, SDK disclosure, policy references, plus the questionnaires and privacy-policy editor. Not a legal determination or Google Play certification. |
| Publishing | Connection and credential readiness, package identity, immutable manifest, visual publishing state machine derived from persisted jobs, unknown-outcome warnings, plus previews, approvals, operations and reconciliation. No production rollout control exists. |
| Play Console | Approval-bound browser assistance workspace. |
| Approvals | Inbox across applications with exact scope, fingerprint, source evidence, expiration and consequence. No approve-all; delegated approvals link to their owning workspace. |
| Activity and Audit | Searchable, filterable timeline from persistent records with JSON and text export. |
| Settings | Theme and environment readiness with configuration instructions; no secret values or key paths. |

## Screenshots

Captured from the real backend fixture and the production build by `frontend/e2e/dashboard_e2e.py` (Chromium, desktop 1440 px and mobile 390 px). Phase 11: [`screenshots/phase11/`](screenshots/phase11/), including application switching, error recovery and sign-out. Phase 10: [`screenshots/phase10/`](screenshots/phase10/).

![Overview](screenshots/phase11/desktop-01-overview.png)
![Workflow monitor](screenshots/phase11/desktop-10-workflow-complete.png)
![Approval inbox](screenshots/phase11/desktop-09-approvals.png)

## Testing

- `npm test` — Vitest unit and component tests (routing, theme, API client, navigation, wizard, approvals, workflow monitor, listings, assets, compliance, publishing state machine, error and cancellation handling, secret protection).
- `python frontend/e2e/dashboard_e2e.py` — 15-stage browser journey (also run by the CI `browser-acceptance` job). It covers sign-in, the release workflow, approvals, application switching, error recovery, CSRF refusal, logout and replay rejection, and the mobile layout. It fails if any request leaves the loopback interface. It runs against the controlled backend in `frontend/e2e/fixture_server.py` (real API, mock Google Play and AI, isolated database; only hosted-policy checks for the reserved `policy.fixture.test` host are answered locally). Requires an operator-approved Playwright Chromium. It refuses to start if its ports are occupied, so a stale build can never be tested by mistake.

## Known limitations

- Activity history loads 100 records at a time; **Load older activity** follows the server cursor.
- The dependency graph scrolls horizontally for wide workflows.
