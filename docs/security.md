# Security

PlayPublish AI is a local-first, single-developer tool that holds release evidence, signing references and (optionally) Google Play credentials. This document describes the controls that protect them as of Phase 11. The threat analysis behind them is in [threat-model.md](threat-model.md).

## Authentication and sessions

| Control | Implementation |
| --- | --- |
| Password check | Argon2 hash; the hash is verified even for unknown usernames, and errors are identical (`Invalid username or password`). |
| Login rate limiting | Attempts are **reserved atomically in the database before** the password hash is checked (`auth_rate_limits`, conditional `UPDATE … attempts < limit`). Shared by every backend process. |
| Buckets | Per client address (`LOGIN_CLIENT_LIMIT` per `LOGIN_CLIENT_WINDOW_SECONDS`, IPv6 grouped by /64) and per account (`LOGIN_ACCOUNT_LIMIT` per window). All unknown usernames share one bucket, so username variation creates neither extra allowance nor unbounded records. Expired windows are deleted on every login. |
| Lockout protection | A browser that signed in successfully receives an HttpOnly, HMAC-signed device cookie. It has its own allowance and is exempt from the account-wide bucket, so a distributed attacker cannot lock the developer out. Recovery: `python -m backend.maintenance reset-login-limits`. |
| `Retry-After` | Every 429 carries the seconds remaining in the window. |
| Reverse proxies | `X-Forwarded-For`/`X-Forwarded-Proto` are honoured only when the peer is listed in `TRUSTED_PROXIES`, and then only the right-most untrusted hop is used. uvicorn's own proxy handling is disabled in the image (`--no-proxy-headers`). |
| Browser sessions | Opaque token in an **HttpOnly, SameSite=Strict** cookie (`pp_session`; `__Host-pp_session` with `Secure` over HTTPS or `SESSION_COOKIE_SECURE=true`). Only a SHA-256 hash is stored (`auth_sessions`). JavaScript never sees the token; nothing is written to web storage. |
| CSRF | Every POST/PUT/PATCH/DELETE with a cookie session needs `X-CSRF-Token` = HMAC(`APP_AUTH_SECRET`, session id) and an allowed `Origin` (or a same-site `Sec-Fetch-Site`). The token is returned by `/auth/login` and `/auth/session` and held only in memory. |
| Expiry | Idle timeout `SESSION_IDLE_MINUTES` (default 30), absolute lifetime `SESSION_ABSOLUTE_HOURS` (default 12). |
| Rotation | A login always replaces any presented session (fixation protection); `POST /auth/session/rotate` issues a new token, and the old one stops working after 30 seconds. |
| Revocation | `POST /auth/logout`, `POST /auth/logout-all` (every browser and API session), `GET /auth/sessions`. Revoked tokens are rejected immediately (replay returns 401). |
| API clients | `POST /auth/token` issues revocable opaque bearer tokens for non-browser clients (tests, scripts). They are never read from cookies (no CSRF exposure) and requests carrying `Origin` are refused. Disable with `API_TOKEN_AUTH_ENABLED=false`. |

Safe loopback development: plain HTTP on `127.0.0.1`/`localhost` works because `SESSION_COOKIE_SECURE=auto` omits `Secure` only for non-HTTPS requests. Authentication, CSRF, rate limits and session expiry are never relaxed in development. Use the same host name for the dashboard and API (`localhost` with `localhost`, or `127.0.0.1` with `127.0.0.1`): they are different sites to the browser.

## Signing credentials

- Signing profiles reference secrets **by name only** and only in the `PLAYPUBLISH_SIGNING_` namespace. `OPENAI_API_KEY`, `GITHUB_TOKEN`, `DATABASE_URL`, `APP_AUTH_SECRET` and every other variable are rejected at the schema.
- The administrator binds each reference to application IDs or package names in `SIGNING_SECRET_BINDINGS` (JSON). An unbound reference cannot be used, even by an existing profile. The wildcard `*` is ignored when `APP_ENV=production`.
- `keytool`, `jarsigner` and `apksigner` run with a minimal environment: tool paths plus the two bound secrets, nothing else.
- `GET …/signing-profiles/{id}/credential-status` reports `available`, `unavailable`, `not_bound` or `invalid_reference` per secret. No API, log, screenshot or export returns a secret value, keystore password or private key path.
- Keys are never generated, rotated or replaced without the explicit key-generation approval. Rotation guidance: create a new namespaced variable, bind it, create a new profile, verify its certificate, approve it, then remove the old binding.

## Application and artifact isolation

- Every route that takes an object ID scopes it to the application in the path (forged or cross-application IDs return 404). Covered by `test_phase11_isolation.py` and the earlier phase tests.
- The Android package of an application is recorded from the first **verified** analysis, never changed afterwards, and never copied to a second real application. Every package guard (browser sessions and jobs, capture, Google Play connection) treats an unknown package as a mismatch.
- Simulated applications cannot configure or test a non-mock Google Play connection, open live Play Console sessions or jobs, or retry real analyses and builds. Simulated evidence never satisfies real release requirements.
- Artifact paths reject absolute paths, `..`, `.`, empty segments and symlinks. Writes are atomic (temporary file, fsync, exclusive link). Downloads re-hash the file. Large AAB checksums and asset exports are streamed.
- Request bodies: JSON is limited to 2 MiB. Multipart and octet-stream uploads are limited to `MAX_REQUEST_BODY_MB` (default 32); individual routes apply tighter limits (keystore 20 MiB, image 12 MiB).
- Retention never deletes an artifact referenced by a release manifest, compliance report, capture or valid orchestration reference, and deletes files only after the database rows are committed.

## Publishing and browser safety

- **Uncertain mutations.** An uncertain Google Play mutation blocks its edit and the shared package lease. No further operation, including commit, can be enqueued on that edit until the developer reconciles it. Reconciling an uncertain `create_edit` frees the connection's edit slot.
- **Pre-request failures.** A check that fails before any request is sent (approval expired, manifest stale, lease lost) is recorded as a definite failure, not as unknown.
- **Manifest binding.** Edits created for another release manifest cannot be reused.
- **Single-use approvals.** Each publishing approval authorizes exactly one operation: it is consumed atomically when the job is enqueued and re-checked at execution.
- **Exact previews.** Track-update previews bind the exact snapshot that is executed.
- **Complete manifests.** Every approved listing locale is included or explicitly excluded, and images upload in the approved order.
- **Browser identity.** Live mutating browser plans name the Play Console developer and app IDs, bound into the approved fingerprint and checked before every mutation.
- **Browser profiles.** Profiles are owner-only and fail closed.
- **Production.** Production publishing stays disabled: the internal track only, plus the live package allowlist.
- **Browser evidence.** A screenshot is withheld when a visible embedded frame is present, or when the page URL, mask regions, password fields or sensitivity change during inspection or capture. Authentication pages are never captured.
- **Browser shutdown.** Browser sessions are closed by the worker thread that owns them. A failing close does not leave the other sessions open.
- **Sign-in interruptions.** The interrupted action is re-run after the developer resolves the sign-in, never skipped.

## AI cost and input controls

- A paid listing generation is re-verified inside the route, immediately before budget reservation and the provider call. The exact facts being sent, the commit, the model and the cost ceiling must match the authorization (`PAID_GENERATION_SCOPE`); otherwise the call is refused with 409.
- Compliance AI facts are redacted like listing facts. Model output never becomes a verified fact.
- Monthly budget reservations are atomic. Uncertain usage is charged conservatively. Estimated and reported costs are recorded separately.

## Web protections

- **API response headers:** `Content-Security-Policy: default-src 'none'; frame-ancestors 'none'`, `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, `Cross-Origin-Opener-Policy`, `Cross-Origin-Resource-Policy`, `Permissions-Policy`, and `Cache-Control: no-store`. HSTS is added when `APP_ENV=production` and the request is HTTPS.
- **Dashboard (nginx and Vite preview):** a strict CSP (`script-src 'self'`, `style-src 'self'`, `connect-src` limited to the loopback API, `frame-ancestors 'none'`, `object-src 'none'`).
- **Host and origin checks:**
  - `TrustedHostMiddleware` (`ALLOWED_HOSTS`).
  - Credentialed CORS for the explicit `CORS_ORIGINS` only; a `*` entry is ignored.
- **API documentation:** OpenAPI and interactive docs are off unless `EXPOSE_API_DOCS=true`.
- **Existing protections:**
  - SSRF protection: privacy-policy checks accept only public HTTPS hosts.
  - Redirects are validated.
  - Uploaded images are decoded and validated.

## Supply chain

- **Python dependencies:** pinned with SHA-256 hashes in `requirements/runtime.lock` (container) and `requirements/dev.lock` (CI). Both are generated by `uv pip compile --generate-hashes` for Linux and Python 3.12, and installed with `--require-hashes`.
- **npm dependencies:** `package-lock.json` with `npm ci --ignore-scripts`.
- **Container images:** pinned by registry digest. The API image runs as UID 10001.
- **GitHub Actions:** pinned to full commit SHAs. The workflow has top-level `permissions: contents: read`, and checkout does not persist credentials.
- **CI `security` job:**
  - `pip-audit` (both lock files).
  - `npm audit --audit-level=high`.
  - `bandit` (medium and above).
  - gitleaks over the full history (`.gitleaks.toml`).
  - Trivy image scan (fixable HIGH/CRITICAL fail the job).
  - CycloneDX SBOMs for Python, npm and both images, uploaded as an artifact.

Scan results at the time of writing are in [security-scans/](security-scans/) and summarized in [production-readiness.md](production-readiness.md).

## Recommended branch protection for `main` (not applied automatically)

Repository settings were not changed. Recommended:

- Require a pull request with one approving review, and dismiss stale approvals.
- Require the status check `required-checks`, which aggregates: actionlint, backend, postgres, frontend, compose-smoke, security and browser-acceptance.
- Require branches to be up to date. Block force pushes and branch deletion.
- Enable secret scanning push protection, Dependabot alerts and private vulnerability reporting.
