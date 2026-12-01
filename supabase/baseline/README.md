# Supabase baseline schema (snapshot)

`20261125_baseline_schema_snapshot.sql` is a reproducible snapshot of the hosted `ai-company-db`
schema, taken read-only on 2026-11-25. It exists because the live database has 23 applied
migrations while only 8 were ever committed as files, so a fresh environment could not be rebuilt
from the repository.

## Rules

- **Never apply this to the live database.** It already has this schema. It is deliberately outside
  `supabase/migrations/`, so `supabase db push` will not pick it up.
- Use it only for a new staging / disaster-recovery project:
  `psql "$STAGING_DB_URL" -f supabase/baseline/20261125_baseline_schema_snapshot.sql`
- All statements are idempotent (`if not exists`, `create or replace`, `drop policy if exists`).
- It contains **no data and no secrets**.

## After applying to a new project

1. Insert the API-key hash yourself (the key is never stored in the repo):
   ```sql
   insert into private.ai_company_api_keys (id, key_hash)
   values (1, md5('<NEW_AI_COMPANY_API_KEY>'))
   on conflict (id) do update set key_hash = excluded.key_hash;
   ```
2. Set the same value as `x-ai-company-key` in the app environment (`SUPABASE_AI_COMPANY_KEY` or the
   variable the deployment already uses).
3. Smoke test: an anon request without the header must return `401/42501`; with the header it must
   list `tasks`.

## Known drift (needs owner decision, not changed here)

- Repo migration version `20261113161000` vs live `20261113162449` for the same change; the repo
  file name should be aligned or the live history repaired with `supabase migration repair`.
- No repo migration file existed for `product_inventory`; the baseline now documents it.
- Gate policies use role `public` on payment/CRM tables and `anon` elsewhere. This is reproduced
  as-is; tightening everything to `anon` is a separate, owner-approved change.
- The key check uses unsalted `md5`. Moving to a stronger hash is a runtime change that requires
  owner approval.
