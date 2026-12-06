# Backup and recovery

All operator commands run from the repository root with the backend's environment (`DATABASE_URL` from `.env`, or `--database-url`). Every command prints JSON.

## What to back up

| Data | Location (Compose) | How |
| --- | --- | --- |
| Database (applications, jobs, approvals, audit, sessions) | `/data/playpublish.db` | `python -m backend.maintenance backup` (SQLite) or `pg_dump` (PostgreSQL) |
| Build artifacts and creative assets | `/data/artifacts/` | File copy while the API is stopped, or a volume snapshot |
| Signing keystores | `/data/signing-profiles/` | Separate, encrypted, access-controlled backup. Never stored with general backups |
| Browser evidence | `/data/console-browser-evidence/` | File copy (redacted screenshots only) |
| Browser profiles | `/data/console-browser-profiles/` | **Do not back up.** They contain live Google sessions; sign in again after a restore |
| Secrets (`.env`, signing passwords, Google credentials) | Outside the database | Your secret manager. Backups never contain secret values |

The database stores only SHA-256 hashes of session tokens, and only the *names* of signing secrets. `test_backups_contain_no_session_tokens_or_secret_values` checks this.

## SQLite backup, verification and restore

```powershell
python -m backend.maintenance backup --out backups
python -m backend.maintenance verify backups\playpublish-20261206T120000Z.db
```

- **Backup:** `backup` uses SQLite's online backup API, so it is safe while the API runs. It writes a single self-contained file (journal mode reset from WAL) and a JSON manifest. The manifest holds the file's SHA-256, schema revision, per-table row counts and `PRAGMA integrity_check`.
- **Verify:** `verify` recomputes the checksum, runs the integrity check, and compares the schema revision and row counts with the manifest. A modified backup fails.

Restore:

1. Stop the API.
2. Restore into a **new** file:

   ```powershell
   python -m backend.maintenance restore backups\playpublish-20261206T120000Z.db --to sqlite:///./restored.db
   ```

   `restore` verifies first, never overwrites an existing database, and rechecks integrity and row counts after copying.
3. Check the restored database:

   ```powershell
   python -m backend.maintenance --database-url sqlite:///./restored.db integrity
   ```

   It should report `integrity_check: ok` and `migration_up_to_date: true`, or an older revision if the backup predates the current code; the next start upgrades it.
4. Point `DATABASE_URL` at the restored file, restore the matching artifact directories, and start the API.
5. Sign in again: restored sessions older than their absolute lifetime are rejected. Re-run reconciliation for any publishing or browser job in an `unknown` state before continuing.

Tested by `backend/tests/test_phase11_maintenance.py`, which covers the round trip, tamper detection, the refusal to overwrite, and absence of secrets.

## PostgreSQL

```bash
pg_dump --format=custom --file=playpublish.dump "$DATABASE_URL_WITHOUT_DRIVER"
pg_restore --list playpublish.dump > /dev/null          # verifies the archive is readable
createdb playpublish_restored && pg_restore --no-owner --dbname=playpublish_restored playpublish.dump
python -m backend.maintenance --database-url postgresql+psycopg://…/playpublish_restored integrity
```

## Migration recovery

- **Back up first.** Migrations run at API start (`alembic upgrade head`), so take a backup before upgrading the code.
- **Downgrades are disabled** for data-bearing schema changes. To roll back, restore the pre-upgrade backup and run the previous code version.
- **Check migration state.** `integrity` reports `migration_current` and `migration_head`. If a migration fails part-way on SQLite, restore the backup; do not edit `alembic_version` by hand.

## Integrity checks and cleanup

```powershell
python -m backend.maintenance integrity            # PRAGMA integrity_check, foreign keys, migration state
python -m backend.maintenance cleanup              # dry run: counts only
python -m backend.maintenance cleanup --apply      # removes expired sessions and rate-limit windows
python -m backend.maintenance reset-login-limits   # recover from a password-guessing lockout
```

**Cleanup.** `cleanup` deletes only expired or revoked sessions and expired rate-limit windows. It reports old failed or cancelled jobs but never deletes them, and it never touches artifacts, signing material, release evidence, audit records or anything tied to an unresolved outcome.

**Artifact retention.** The build worker applies artifact retention (`ARTIFACT_RETENTION_DAYS`) only to unreferenced artifacts.

## Retention guidance

| Record | Default | Notes |
| --- | --- | --- |
| Sessions | Deleted 1 day after absolute expiry, or 7 days after revocation | `cleanup --apply` and every login |
| Login rate-limit windows | Deleted when expired | Every login |
| Build artifacts | `ARTIFACT_RETENTION_DAYS=90`, unreferenced only | Release evidence is never deleted |
| Audit log, approvals, reconciliation records | Kept | Export with Activity → Export JSON before any manual archive |
| Browser profiles | Until the developer deletes the profile | Remove after Phase 12 acceptance if no longer needed |
