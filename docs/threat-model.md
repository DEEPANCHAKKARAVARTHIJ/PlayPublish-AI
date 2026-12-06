# Threat model (Phase 11)

## Assets

| Asset | Why it matters |
| --- | --- |
| Upload/signing keystores and their passwords | Compromise allows signing malicious updates for the developer's apps. |
| Google Play service-account credentials | Allow mutating the developer's Play listings and releases. |
| Signed AABs and release manifests | Integrity of what is published. |
| Approvals (listing, asset, compliance, publishing, browser) | Authorize external effects; forgery means unreviewed changes reach Google Play. |
| Play Console browser profile | Holds an authenticated Google session. |
| OpenAI key and monthly budget | Direct cost exposure. |
| GitHub token | Read access to private repositories. |
| Audit and evidence records | Needed to reconcile uncertain outcomes and to attribute actions. |

## Trust boundaries

1. **Browser ↔ API.** The dashboard origin talks to the loopback API with an HttpOnly cookie, a CSRF token and an Origin allowlist. Any other web origin the developer visits is untrusted.
2. **API ↔ workers.** Workers run in-process, with a database-backed queue, leases and fencing. The database is trusted, but stale or concurrent workers are expected.
3. **Workers ↔ untrusted inputs:**
   - repository source and AndroidManifest XML;
   - website and privacy-policy content;
   - Play Console page text;
   - device screens;
   - AI model output.
   All of these are data, never instructions.
4. **Backend ↔ Google.** Live operations go through the allowlisted package, the internal track, operation-bound approvals and package leases.
5. **Build sandbox.** Gradle runs untrusted repository code in a digest-pinned container with no network by default, a read-only root, no host mounts and no credentials.
6. **Operator ↔ host.** Anyone with shell access to the backend host can read `.env` and the data volume. That is out of scope; it is protected by operating-system controls.

## Threats and mitigations

| # | Threat (STRIDE) | Mitigation | Residual risk |
| --- | --- | --- | --- |
| 1 | Password brute force and credential stuffing (S) | Atomic database login reservation before hashing. Client and account buckets, `Retry-After`, shared across processes. | A slow distributed attack within the limits. Use a strong `APP_PASSWORD`. |
| 2 | Lockout DoS against the developer (D) | Signed device cookie exemption, plus a `reset-login-limits` CLI. | A new browser during an active attack must wait for the window or use the CLI. |
| 3 | Session theft via XSS (S/I) | HttpOnly cookie and nothing in web storage. Strict CSP (no inline script). Server-side revocation and idle/absolute expiry. | XSS could still issue requests while the page is open (CSP is the main control). |
| 4 | CSRF from another site (T) | SameSite=Strict, HMAC CSRF token, Origin allowlist, explicit-origin CORS. | None known for the cookie path. Bearer tokens are not ambient. |
| 5 | Session replay after logout (S) | Token hashes are revoked server-side, and logout-all is available. | Tokens copied before logout are invalid after it. |
| 6 | Host header and proxy spoofing (S/T) | `TrustedHostMiddleware`. Forwarded headers are accepted only from `TRUSTED_PROXIES`, using the right-most untrusted hop. | Misconfigured proxy lists. |
| 7 | A signing profile exfiltrates unrelated secrets (I/E) | `PLAYPUBLISH_SIGNING_` namespace, an administrator binding per application, and a minimal subprocess environment. | The administrator binds the wrong application. |
| 8 | Cross-application object references (T/E) | Application-scoped lookups everywhere, plus package identity from verified analysis. | — |
| 9 | Simulated evidence used for a real release (T) | `simulated` flags on applications and reports. Real services refuse simulated apps, and simulated apps cannot reach live Google Play or the Console. | — |
| 10 | Path traversal, symlinks and archive tricks (T/E) | `safe_path` checks raw segments and symlinks. Atomic links. No host-side archive extraction. | — |
| 11 | Stale worker overwrites a newer result (T) | Conditional claims, worker/generation fencing on result writes, bounded reclaims, original deadlines kept. | — |
| 12 | Duplicate or uncertain Google mutation (T/R) | Never auto-retried. An unknown outcome blocks the edit and the package. Reconciliation requires recorded evidence. Pre-request failures are definite. | Google-side partial effects still need a human check in Play Console. |
| 13 | Prompt injection through repository or website text (T) | Model inputs are only verified or confirmed facts, redacted. Prompts frame input as data. Outputs are validated and never promoted to facts. | The model may still produce misleading suggestions; human approval is required. |
| 14 | Paid call with changed inputs after approval (E) | The scope is re-verified at invocation, budget reservation is atomic, and estimates are charged conservatively. | — |
| 15 | Sensitive content in screenshots (I) | Masking, withholding on frames, redirects and password fields, and no capture of authentication pages. | Unknown future Console layouts. Live acceptance is still required. |
| 16 | Unexpected navigation or hostile page text (T) | Top-level navigation is limited to `play.google.com/console` and `accounts.google.com`, with resource hosts allowlisted. Page text is marked untrusted. | — |
| 17 | Dependency or supply-chain compromise (T) | Hash-locked dependencies, digest-pinned images, SHA-pinned actions, audits, SBOMs and least-privilege CI. | A trusted package compromised before its hash was pinned. |
| 18 | Data loss or corruption (D) | Verified single-file backups, restore only to new targets, integrity checks and conservative cleanup. | Backups must be copied off-host by the operator. |
| 19 | Untrusted build code escaping (E) | Isolated container: no network, read-only root, resource limits, no socket or credentials. | Container-runtime vulnerabilities. Keep Docker patched. |
| 20 | Lack of attribution (R) | Approvals and audit rows record the authenticated username. Each request carries a session id. | Single local account: attribution is to that account. |

## Out of scope

- Multi-tenant or multi-user use: there is one local account.
- A compromised backend host or operating-system account.
- Google-side account security (MFA, CAPTCHA). PlayPublish AI never bypasses these controls.
