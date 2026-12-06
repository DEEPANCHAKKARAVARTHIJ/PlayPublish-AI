# Phase 12 real Android acceptance plan

Phase 12 is the first phase allowed to perform real-world actions. Every live step below needs the developer's explicit approval at that moment, and nothing is published to production. Run the read-only diagnostics first:

```powershell
python scripts/phase12_readiness.py --database-url sqlite:///./playpublish.db --json readiness.json
```

The script only detects. It installs nothing, starts no container, makes no Google or OpenAI request, and prints no secret value or path. Anything it cannot prove locally is reported as `unverified`.

## Readiness checklist

| Item | Verify | Status on the Phase 11 development machine |
| --- | --- | --- |
| Java runtime | JDK 17+ (keytool/jarsigner) | ready (JDK 25) |
| Android SDK | `ANDROID_SDK_ROOT`, build-tools with apksigner | ready (platforms 36, 37) |
| Gradle | Fixture repository wrapper, runs inside the worker image | unverified until a real build |
| Docker runtime | Docker Engine/Desktop usable by the backend user | **missing** |
| Trusted Android build image | `BUILD_WORKER_IMAGE` = local image ID built from `build-worker/` on a digest-pinned toolchain base | **missing** |
| Independent validation image | `BUILD_VALIDATOR_IMAGE` from `artifact-validator/` | **missing** |
| Approved Android fixture repository | `ANDROID_FIXTURE_REPOSITORY` + pinned `ANDROID_FIXTURE_COMMIT_SHA` | **missing** |
| Signing profile | Namespaced secrets bound in `SIGNING_SECRET_BINDINGS`; keystore imported or generated with approval; production approval | **missing** |
| ADB and emulator | `adb` on PATH, a disposable emulator online | **missing** |
| Screenshot scenario | Inspected scenario for the fixture app | **missing** |
| OpenAI configuration | `AI_MODE=openai`, key, model, prices, budget | **missing** (mock mode) |
| Google Play API credentials | Service account restricted to the test app | **missing** |
| Authorized existing test application | One package in `GOOGLE_PLAY_LIVE_TEST_PACKAGES`, internal track only | **missing** |
| Play Console browser configuration | Playwright Chromium, `CONSOLE_BROWSER_LIVE_ENABLED`, manual sign-in | unverified (Chromium installed, live disabled) |

## Acceptance sequence (each step needs explicit approval)

1. **Real build.** Build the pinned fixture commit in the isolated worker, independently validate the APK and AAB, and confirm the checksums are re-verified on download. The CI `android-build-integration` job automates this once the repository variables are set.
2. **Signing.** Import the upload keystore with the bound namespaced secrets, compare the expected upload certificate, approve production signing, and build a signed AAB.
3. **Gameplay capture.** Select the APK built from the release commit, a disposable emulator and the inspected scenario. Run a capture with `gameplay_capture=required` and confirm the screenshots are approved and verified in QA.
4. **Live AI listing.** Authorize one paid generation at the shown estimate, and confirm the reported usage is recorded separately from the estimate. Reject the listing if anything is wrong.
5. **Google Play API (internal track only).**
   1. Configure the live connection for the allowlisted package and approve the temporary connection test.
   2. Create an edit; upload the AAB, listings and images; validate.
   3. Commit only after the developer reviews the exact preview.
   4. Never select production.
6. **Play Console browser.** Sign in manually in the visible browser, including any MFA or CAPTCHA, and confirm the account. Run read-only readiness first, then any approved plan.
7. **Reconciliation drill.** Simulate an interrupted mutation, reconcile it with Play Console evidence, and confirm the package lease returns to normal.
8. **Backup and restore.** Back up after acceptance, restore to a new database, and verify integrity.

## Exit criteria

- Every step above completed with recorded evidence: CI run links, checksums, redacted screenshots, audit export.
- No production track touched. No automatic publishing. No unreconciled unknown outcomes.
- `docs/production-readiness.md` updated with what was actually verified.
