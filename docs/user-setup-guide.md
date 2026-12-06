# User setup guide

This guide gets the dashboard running locally and walks through a safe first release preparation. Nothing here publishes an application.

## 1. Install and start

```powershell
Copy-Item .env.example .env          # set APP_PASSWORD and APP_AUTH_SECRET
python -m venv .venv; .\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
uvicorn backend.main:app --host 127.0.0.1 --port 8000
```

In a second terminal:

```powershell
cd frontend; npm ci; npm run dev
```

Open `http://127.0.0.1:5173` and sign in with `APP_USERNAME` / `APP_PASSWORD`. Alternatively run `docker compose up --build` and open `http://127.0.0.1:8080`.

## 2. Check the environment

Open **Settings**. Each component shows its readiness state and the exact configuration step. Mock modes need nothing beyond the required variables; real builds, AI, capture, Google Play and live Console assistance each need the items listed (see [environment-configuration.md](environment-configuration.md)).

## 3. Try a simulated release first

1. **Applications → Add application**, tick **Simulated application**. Simulated applications use a deterministic fixture repository and explicitly simulated artifacts; they are isolated from every real service and can never be published.
2. **Prepare Release** (top bar). Walk the eight steps: application and commit, build and signing, listing languages and AI mode, creative template and gameplay capture, compliance, testing track (internal only), review of costs and prerequisites, start.
3. **Workflows** shows the dependency graph. Steps run automatically and pause at developer gates.
4. Approve each gate in its owning workspace: **Store Listings** (checksum-bound listing approval), **Creative Assets** (approve each image; add approved images to the release order), **Compliance** (answer the questionnaires, confirm facts, verify the hosted privacy policy, approve).
5. **Approvals** lists everything waiting. The release-package review is approved there with an explicit acknowledgement that it authorizes no Google Play action.
6. The publishing dry-run completes. **Activity and Audit** exports a sanitized JSON or text record of everything that happened.

## 4. Prepare a real release

Add the application with its GitHub URL, open it, **Validate repository** and analyze a commit. Configure the build worker and validator images and a production-approved signing profile (**Builds → Signing profiles**). Then run **Prepare Release** in *local* mode. The workflow pauses with an explicit list whenever configuration, evidence, signing approval or compliance confirmations are missing.

*Live preparation* only prepares an internal-testing operation plan. Every Google Play API operation is previewed and approved individually in **Publishing**; committing an edit never sends it for review, and production rollout is not available.

## Safety boundaries

- Internal approvals are not Google Play approvals.
- No "approve all": each approval is decided by the service that owns it.
- Unknown external outcomes block the package until you reconcile them with evidence from Play Console; they are never retried automatically.
- Real Android build acceptance, live gameplay capture, live AI generation and live Google Play publishing have not been verified.
