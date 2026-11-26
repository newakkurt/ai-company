# Backup and restore drill

The code can export, verify and plan a restore. **No drill has been performed against the live
database yet** — that needs your Supabase credentials and a scratch target, so it is an owner action.
Until a drill is recorded below, do not claim backup/restore is proven.

## What is exported
Read-only copy of 23 durable tables (tasks, events, agent outputs, dead letters, approvals, CRM, mail send log,
product releases incl. the artifact, inventory, memberships, payment events/ledger, entitlements, provider payouts,
bank settlements) as one JSONL file per table plus `manifest.json` (row counts + SHA-256).

Never exported: the `product_download_tokens` table, and any column whose name contains
token / secret / password / api key / private key. Delivery links are re-issued after a restore.
The backup **contains personal data** (buyer and CRM e-mails). Files are created `0600`; keep the directory
private or encrypted, never commit it (`backups/` is git-ignored).

## Run it (on a machine that has the Supabase variables from `.env.example`)
```bash
python -m company.cli backup-export --out backups/2026-11-26     # new, empty directory; exit 1 if any table failed
python -m company.cli backup-verify backups/2026-11-26           # re-hash + re-count; exit 1 on any problem
python -m company.cli backup-plan   backups/2026-11-26           # dry run: load order + what must be regenerated
```

## Restore drill (owner, against a scratch Supabase project or branch — never production first)
1. Create an empty scratch project/branch and apply `supabase/migrations/*` so the schema exists.
2. Load the tables in the `load_order` printed by `backup-plan` (parents first) with the Supabase SQL editor,
   `psql \copy`, or a short script using the service key of the **scratch** project.
3. Compare row counts per table with `manifest.json`; spot-check one task with its outputs, one CRM company with
   its offers, one payment ledger row, and the product release SHA-256 against the stored artifact.
4. Re-issue delivery links for active entitlements (tokens are not restored).
5. Record the date, backup size, restore time and any discrepancy in the table below.

| Date | Source | Backup rows | Restore target | Result | Notes |
|------|--------|-------------|----------------|--------|-------|
| _none yet_ | | | | | |

Suggested cadence once proven: weekly export, keep the last 4, store off the Render filesystem (it is ephemeral).
