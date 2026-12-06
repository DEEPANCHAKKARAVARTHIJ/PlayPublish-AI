# Production readiness (internal testing)

PlayPublish AI is suitable for **internal-testing use by one developer on a loopback deployment** once the Phase 12 live acceptance has passed. It is not a multi-user or internet-facing service, and production-track publishing stays disabled.

## Verified in Phase 11 (automated, local and CI)

- **Authentication and sessions:** atomic login limits, HttpOnly cookie sessions, CSRF, revocation, expiry, rotation. Tested on SQLite and PostgreSQL.
- **Signing secrets:** namespaced, administrator-bound, minimal subprocess environment.
- **Isolation:** application and package identity, simulated/real isolation, path safety.
- **Publishing safety:** uncertain outcomes block edits, reconciliation frees edit slots, pre-request failures are definite.
- **Browser evidence:** fail-closed redaction for frames and redirects, clean shutdown.
- **Required gameplay capture** semantics.
- **Workers:** fencing, bounded reclaims, survival of transient errors, multi-worker claims on PostgreSQL.
- **AI:** paid-call scope re-verified at invocation.
- **Operations:** backups, verification, restore and integrity checks.
- **Dashboard:**
  - database-side activity pagination and batched summaries (see [performance](performance/README.md));
  - correct state on application switching;
  - one approval control per asset.
- **Browser acceptance in Chromium:** the full dashboard journey including sessions, CSRF, error recovery and network isolation, plus the Play Console fixture tests.
- **Supply chain:**
  - hash-locked dependencies;
  - digest-pinned images and a non-root API container;
  - SHA-pinned actions and least-privilege CI;
  - dependency, secret, static and container scans, and SBOMs.

## Security scan results (Phase 11 branch, local run)

| Scanner | Result |
| --- | --- |
| pip-audit (`requirements/runtime.lock`, `dev.lock`) | **0 known vulnerabilities** after upgrading Pillow 11.3.0 → 13.0.0 (76 advisories fixed, image parsing of untrusted uploads and device screenshots) and pytest 8.4.2 → 9.2.0 (1 advisory, test-only). The full suite passes on both. |
| npm audit (dashboard) | **0 vulnerabilities** (0 low, moderate, high or critical) |
| bandit (medium+) | **0 open findings**. 7 reviewed: 3 container-internal `/tmp` tmpfs mounts (false positives), 2 XML parses guarded by DOCTYPE/ENTITY rejection, 1 quoted SQLite identifier from `sqlite_master`, 1 SHA-1 identifier now `usedforsecurity=False`. |
| gitleaks (full history, CI) | **No leaks**. One earlier finding was a deliberately fake benchmark secret in `scripts/perf_dashboard.py`. The script now generates random throwaway values, and that exact fake value is allowlisted because it remains in commit `70aaa6c`. |
| Trivy (API and dashboard images, CI) | **0 fixable HIGH/CRITICAL** in run 47658276371. The first scan found 7 fixable HIGH findings (OpenSSL CVE-2026-107494 and a second OpenSSL CVE, plus zstd CVE-2026-124851) in the Debian base layer of the API image. The images now apply distribution security updates at build time. Python packages in the image: 0. |
| CycloneDX SBOMs (CI) | Python runtime, dashboard npm tree, and both images; uploaded as the `sbom-<run id>` artifact (14-30 day retention). |

## Unresolved items and accepted risks

| Item | Severity | Mitigation |
| --- | --- | --- |
| Real Android build, signing, device capture, live OpenAI, Google sign-in and Play publishing have never run | High (unverified behaviour) | Phase 12 plan; every live step is approval-gated |
| A paid listing generation that failed at the provider leaves its workflow step waiting (the same idempotency key replays the failure) | Low | Start a new workflow run or generate from Store Listings; no double charge occurs |
| Dry-run publishing uses the local simulated adapter, so dry-run records look like mock records | Low | Clearly labelled `simulated`; no Google request is possible in dry run |
| Browser profile permissions are best-effort on Windows (`chmod` has no effect) | Medium | Keep `CONSOLE_BROWSER_PROFILE_DIR` inside the user profile on an encrypted disk; delete profiles after acceptance |
| Page-level package/developer identity checks rely on Play Console text | Medium | Verified only against local fixtures; part of Phase 12 live acceptance |
| Existing Docker volumes created as root by earlier images | Operational | The API now runs as UID 10001. Once: `docker compose run --rm --user root api chown -R 10001:10001 /data` |
| Single local account | By design | Audit attributes actions to that account and session |

## Deployment rules

- Keep published ports on `127.0.0.1` (the Compose default). Do not expose the API publicly.
- Exposing it beyond loopback is outside the supported configuration unless **all** of the following are in place:
  - TLS termination by a reverse proxy, listed in `TRUSTED_PROXIES`;
  - `SESSION_COOKIE_SECURE=true` and `APP_ENV=production`;
  - `ALLOWED_HOSTS` and `CORS_ORIGINS` set to the exact HTTPS names;
  - the dashboard CSP `connect-src` updated to the HTTPS API origin;
  - a strong `APP_PASSWORD` and a 32+ character random `APP_AUTH_SECRET`;
  - network-level access control (VPN or an IP allowlist).
- Back up before every upgrade ([backup-and-recovery.md](backup-and-recovery.md)).
