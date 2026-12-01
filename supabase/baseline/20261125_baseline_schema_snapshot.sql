-- AI Company: reproducible baseline of the hosted Supabase schema.
--
-- Source: read-only inspection of project "ai-company-db" on 2026-11-25
-- (23 applied migrations; only 8 of them existed as files in this repository).
-- This file is NOT in supabase/migrations on purpose: the live database already has this
-- schema, so it must never be pushed there. Use it to build a fresh staging/DR project:
--   psql "$STAGING_DB_URL" -f supabase/baseline/20261125_baseline_schema_snapshot.sql
-- Every statement is idempotent. It reproduces structure, constraints, indexes, RLS policies and
-- the API-key gate. It contains NO data and NO secrets (see README.md for the key step).

create extension if not exists pgcrypto;   -- gen_random_uuid() on older Postgres builds

-- ---------------------------------------------------------------------------------------------
-- Core task tables
-- ---------------------------------------------------------------------------------------------
create table if not exists public.tasks (
    task_id text primary key,
    description text not null,
    status text not null,
    owner text not null,
    execution_mode text not null,
    approval_required boolean not null default true,
    created_at timestamptz not null,
    updated_at timestamptz not null
);

create table if not exists public.events (
    event_id text primary key,
    task_id text not null references public.tasks(task_id) on delete cascade,
    event_type text not null,
    actor text not null,
    details_json jsonb not null default '{}'::jsonb,
    created_at timestamptz not null
);

create table if not exists public.assignments (
    assignment_id text primary key,
    task_id text not null references public.tasks(task_id) on delete cascade,
    agent_id text not null,
    status text not null default 'suggested',
    assigned_at timestamptz not null,
    unique (task_id, agent_id)
);

create table if not exists public.agent_outputs (
    output_id text primary key,
    task_id text not null references public.tasks(task_id) on delete cascade,
    agent_id text not null,
    output_text text not null,
    created_at timestamptz not null
);

create table if not exists public.knowledge_notes (
    note_id text primary key,
    title text not null,
    body text not null,
    tags jsonb not null default '[]'::jsonb,
    created_at timestamptz not null
);

create table if not exists public.dead_letter_tasks (
    task_id text primary key references public.tasks(task_id) on delete cascade,
    description text not null,
    retry_count integer not null default 0 check (retry_count >= 0),
    last_error jsonb not null default '{}'::jsonb,
    task_snapshot jsonb not null default '{}'::jsonb,
    archived_at timestamptz not null default now()
);

-- ---------------------------------------------------------------------------------------------
-- Memberships and payments
-- ---------------------------------------------------------------------------------------------
create table if not exists public.memberships (
    subscription_id text primary key,
    supporter_email text,
    supporter_name text,
    membership_level_id bigint not null,
    membership_level_name text,
    amount numeric not null,
    currency text not null,
    status text not null,
    current_period_end timestamptz,
    task_id text references public.tasks(task_id),
    updated_at timestamptz not null default now(),
    current_period_start timestamptz
);

create table if not exists public.payment_events (
    event_id text primary key,
    event_type text not null,
    subscription_id text,
    processed boolean not null default true,
    received_at timestamptz not null default now()
);

create table if not exists public.payment_ledger (
    event_id text primary key,
    event_type text not null,
    subscription_id text,
    product_code text not null default 'netcmd_pro',
    gross_amount numeric not null,
    currency text not null,
    platform_fee_amount numeric not null default 0,
    processing_fee_estimate numeric not null default 0,
    net_estimate numeric not null default 0,
    entry_status text not null default 'recognized',
    provider_created_at timestamptz,
    received_at timestamptz not null default now(),
    raw_event jsonb not null default '{}'::jsonb
);

create table if not exists public.provider_payouts (
    payout_id uuid primary key default gen_random_uuid(),
    provider text not null default 'buymeacoffee',
    provider_payout_id text unique,
    amount numeric not null,
    currency text not null default 'USD',
    status text not null default 'pending',
    initiated_at timestamptz,
    paid_at timestamptz,
    note text,
    created_at timestamptz not null default now()
);

create table if not exists public.bank_settlements (
    settlement_id uuid primary key default gen_random_uuid(),
    provider_payout_id text,
    amount numeric not null,
    currency text not null default 'USD',
    bank_reference text,
    received_at timestamptz not null,
    note text,
    created_at timestamptz not null default now()
);

-- ---------------------------------------------------------------------------------------------
-- CRM
-- ---------------------------------------------------------------------------------------------
create table if not exists public.crm_companies (
    company_id text primary key,
    company_name text not null,
    normalized_name text not null,
    country text not null default 'Unknown',
    website text,
    industry text,
    company_size text,
    source_name text not null,
    source_url text not null,
    source_type text not null default 'public_web',
    public_contact_channel text,
    business_email text,
    need_summary text,
    fit_reason text,
    score integer not null default 0 check (score >= 0 and score <= 100),
    score_breakdown jsonb not null default '{}'::jsonb,
    stage text not null default 'new' check (stage in
        ('new','qualified','proposal','negotiation','won','lost','nurture','suppressed')),
    do_not_contact boolean not null default false,
    suppression_reason text,
    last_researched_at timestamptz,
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now(),
    source_validation_status text not null default 'not_checked',
    source_http_status integer,
    source_page_title text,
    source_checked_at timestamptz,
    source_validation_note text,
    unique (normalized_name, country)
);

create table if not exists public.crm_contacts (
    contact_id text primary key,
    company_id text references public.crm_companies(company_id) on delete set null,
    full_name text,
    role text,
    email text,
    normalized_email text,
    source_name text not null,
    source_url text not null,
    legal_basis text not null default 'unverified',
    consent_status text not null default 'unknown' check (consent_status in
        ('unknown','consented','withdrawn','not_required_verified')),
    do_not_contact boolean not null default false,
    unsubscribed_at timestamptz,
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now()
);

create table if not exists public.crm_activities (
    activity_id text primary key,
    company_id text references public.crm_companies(company_id) on delete set null,
    contact_id text references public.crm_contacts(contact_id) on delete set null,
    activity_type text not null,
    direction text,
    subject text,
    summary text,
    source_url text,
    created_at timestamptz not null default now()
);

create table if not exists public.crm_offers (
    offer_id text primary key,
    company_id text not null references public.crm_companies(company_id) on delete cascade,
    contact_id text references public.crm_contacts(contact_id) on delete set null,
    product_name text not null,
    currency text not null default 'USD',
    amount numeric,
    proposal_text text not null,
    email_subject text not null,
    email_body text not null,
    status text not null default 'draft' check (status in
        ('draft','approved','sent','accepted','rejected','expired')),
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now()
);

create table if not exists public.crm_followups (
    followup_id text primary key,
    company_id text references public.crm_companies(company_id) on delete cascade,
    contact_id text references public.crm_contacts(contact_id) on delete set null,
    offer_id text references public.crm_offers(offer_id) on delete set null,
    due_at timestamptz not null,
    status text not null default 'pending' check (status in
        ('pending','done','cancelled','suppressed')),
    note text,
    created_at timestamptz not null default now(),
    last_notified_at timestamptz
);

create table if not exists public.crm_mail_log (
    mail_id text primary key,
    external_message_id text,
    thread_id text,
    contact_email text,
    normalized_email text,
    direction text not null check (direction in ('inbound','outbound')),
    category text not null default 'unclassified',
    sentiment text,
    subject text,
    snippet text,
    action_required boolean not null default false,
    draft_body text,
    sent boolean not null default false,
    do_not_contact boolean not null default false,
    created_at timestamptz not null default now()
);

create table if not exists public.crm_suppressions (
    suppression_id text primary key,
    normalized_email text not null unique,
    reason text not null,
    source text not null,
    created_at timestamptz not null default now()
);

-- ---------------------------------------------------------------------------------------------
-- Approvals, mail limits, product releases, entitlements, downloads, inventory
-- ---------------------------------------------------------------------------------------------
create table if not exists public.approval_requests (
    approval_id text primary key,
    action text not null,
    scope_json jsonb not null default '{}'::jsonb,
    requested_by text not null,
    status text not null default 'pending' check (status in
        ('pending','approved','rejected','consumed','expired')),
    requested_at timestamptz not null default now(),
    expires_at timestamptz not null,
    decided_at timestamptz,
    decided_by text,
    decision_note text,
    consumed_at timestamptz
);

create table if not exists public.mail_send_log (
    message_id text primary key,
    sender_email text not null,
    status text not null default 'reserved' check (status in ('reserved','sent','failed')),
    reserved_at timestamptz not null default now(),
    sent_at timestamptz,
    error_type text
);

create table if not exists public.product_releases (
    product_id text primary key,
    name text not null,
    version text not null,
    summary text not null,
    release_status text not null default 'review_required',
    manifest_json jsonb not null default '{}'::jsonb,
    artifact_base64 text not null,
    sha256 text not null check (length(sha256) = 64),
    artifact_bytes integer not null check (artifact_bytes > 0 and artifact_bytes <= 1500000),
    created_at timestamptz not null default now()
);

create table if not exists public.product_entitlements (
    entitlement_id text primary key,
    event_id text not null unique,
    subscription_id text not null unique,
    product_id text not null references public.product_releases(product_id),
    buyer_email text,
    buyer_name text,
    status text not null default 'active' check (status in
        ('active','paused','cancelled','refunded','revoked')),
    delivery_status text not null default 'pending' check (delivery_status in
        ('pending','sent','manual_required','failed')),
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now(),
    delivered_at timestamptz
);

create table if not exists public.product_download_tokens (
    token_hash text primary key check (length(token_hash) = 64),
    entitlement_id text not null unique references public.product_entitlements(entitlement_id),
    expires_at timestamptz not null,
    max_downloads integer not null default 5 check (max_downloads >= 1 and max_downloads <= 20),
    download_count integer not null default 0 check (download_count >= 0),
    status text not null default 'active' check (status in ('active','revoked')),
    created_at timestamptz not null default now(),
    last_downloaded_at timestamptz
);

create table if not exists public.product_inventory (
    product_id text primary key references public.product_releases(product_id) on delete cascade,
    sku text not null unique,
    category text not null default 'software',
    product_kind text not null default 'digital',
    catalog_status text not null default 'draft' check (catalog_status in
        ('draft','review','ready','listed','archived')),
    price_minor integer check (price_minor is null or price_minor >= 0),
    currency text not null default 'USD' check (currency ~ '^[A-Z]{3}$'),
    stock_policy text not null default 'unlimited_digital' check (stock_policy in
        ('unlimited_digital','limited')),
    quantity integer check (quantity is null or quantity >= 0),
    tags text[] not null default '{}'::text[],
    internal_notes text not null default ''::text,
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now()
);

-- ---------------------------------------------------------------------------------------------
-- Indexes
-- ---------------------------------------------------------------------------------------------
create index if not exists idx_tasks_status on public.tasks (status);
create index if not exists idx_events_task on public.events (task_id);
create index if not exists idx_assignments_task on public.assignments (task_id);
create index if not exists idx_agent_outputs_task on public.agent_outputs (task_id);
create index if not exists idx_knowledge_created on public.knowledge_notes (created_at desc);
create index if not exists idx_dead_letter_archived_at on public.dead_letter_tasks (archived_at desc);
create index if not exists idx_memberships_task_id on public.memberships (task_id);
create index if not exists payment_ledger_received_idx on public.payment_ledger (received_at desc);
create index if not exists payment_ledger_subscription_idx on public.payment_ledger (subscription_id);
create unique index if not exists bank_settlements_provider_reference_unique
    on public.bank_settlements (provider_payout_id, bank_reference);
create index if not exists crm_companies_score_idx on public.crm_companies (score desc, updated_at desc);
create unique index if not exists crm_companies_website_uq on public.crm_companies (lower(website))
    where website is not null and website <> '';
create index if not exists idx_crm_companies_source_validation
    on public.crm_companies (source_validation_status, updated_at desc);
create unique index if not exists crm_contacts_email_uq on public.crm_contacts (normalized_email)
    where normalized_email is not null and normalized_email <> '';
create index if not exists idx_crm_contacts_company_id on public.crm_contacts (company_id);
create index if not exists idx_crm_activities_company_id on public.crm_activities (company_id);
create index if not exists idx_crm_activities_contact_id on public.crm_activities (contact_id);
create index if not exists idx_crm_offers_company_id on public.crm_offers (company_id);
create index if not exists idx_crm_offers_contact_id on public.crm_offers (contact_id);
create index if not exists crm_followups_due_idx on public.crm_followups (due_at) where status = 'pending';
create index if not exists idx_crm_followups_company_id on public.crm_followups (company_id);
create index if not exists idx_crm_followups_contact_id on public.crm_followups (contact_id);
create index if not exists idx_crm_followups_offer_id on public.crm_followups (offer_id);
create index if not exists crm_mail_log_email_idx on public.crm_mail_log (normalized_email, created_at desc);
create index if not exists idx_approval_requests_action_status on public.approval_requests (action, status);
create index if not exists idx_approval_requests_status_created
    on public.approval_requests (status, requested_at desc);
create unique index if not exists idx_approval_requests_human_review_pending
    on public.approval_requests ((scope_json ->> 'task_id'), (scope_json ->> 'reason'))
    where action = 'human_review' and status = 'pending';
create index if not exists idx_mail_send_log_daily
    on public.mail_send_log (reserved_at desc, status, sender_email);
create index if not exists idx_product_releases_created on public.product_releases (created_at desc);
create index if not exists idx_product_entitlements_buyer
    on public.product_entitlements (buyer_email, created_at desc);
create index if not exists idx_product_entitlements_product_id on public.product_entitlements (product_id);
create index if not exists idx_product_inventory_catalog_status
    on public.product_inventory (catalog_status, updated_at desc);

-- ---------------------------------------------------------------------------------------------
-- API-key gate: PostgREST pre-request function + RLS policies keyed on a transaction-local flag
-- ---------------------------------------------------------------------------------------------
create schema if not exists private;

create table if not exists private.ai_company_api_keys (
    id integer primary key,
    key_hash text
);

create or replace function private.check_ai_company_api_key()
 returns void
 language plpgsql
 security definer
 set search_path to 'pg_catalog'
as $function$
declare
 request_role text;
 provided_key text;
 stored_hash text;
begin
 request_role := nullif(current_setting('request.jwt.claims', true), '')::json ->> 'role';
 if request_role is distinct from 'anon' then return; end if;
 provided_key := coalesce(nullif(current_setting('request.headers', true), '')::json ->> 'x-ai-company-key', '');
 select key_hash into stored_hash from private.ai_company_api_keys where id = 1;
 if provided_key = '' or stored_hash is null or md5(provided_key) <> stored_hash then
  raise exception 'Unauthorized' using errcode = '42501';
 end if;
 perform set_config('app.ai_company_authorized', 'true', true);
end;
$function$;

-- Live state: both roles have USAGE on the private schema (needed to call the pre-request function).
grant usage on schema private to anon, authenticator;

-- RLS on every public table, one gate policy each. The live policy role list is `anon` for most
-- tables and `public` for the payment/CRM tables; both are reproduced exactly (see
-- supabase/proposed for a tightening proposal that is NOT applied).
do $$
declare
    t text;
    public_role_tables text[] := array['bank_settlements','crm_activities','crm_companies','crm_contacts',
        'crm_followups','crm_mail_log','crm_offers','crm_suppressions','payment_ledger','provider_payouts'];
    all_tables text[] := array['agent_outputs','approval_requests','assignments','bank_settlements',
        'crm_activities','crm_companies','crm_contacts','crm_followups','crm_mail_log','crm_offers',
        'crm_suppressions','dead_letter_tasks','events','knowledge_notes','mail_send_log','memberships',
        'payment_events','payment_ledger','product_download_tokens','product_entitlements',
        'product_inventory','product_releases','provider_payouts','tasks'];
    role_clause text;
begin
    foreach t in array all_tables loop
        execute format('alter table public.%I enable row level security', t);
        execute format('drop policy if exists ai_company_gate on public.%I', t);
        role_clause := case when t = any(public_role_tables) then 'public' else 'anon' end;
        execute format(
            'create policy ai_company_gate on public.%I for all to %s '
            'using ((select current_setting(''app.ai_company_authorized'', true)) = ''true'') '
            'with check ((select current_setting(''app.ai_company_authorized'', true)) = ''true'')',
            t, role_clause);
    end loop;
end $$;

-- Atomic download consumption (invoker rights; guarded by the same flag).
create or replace function public.consume_product_download(p_token_hash text)
 returns jsonb
 language plpgsql
 set search_path to 'public', 'pg_temp'
as $function$
declare
    v_token public.product_download_tokens%rowtype;
    v_entitlement public.product_entitlements%rowtype;
    v_product public.product_releases%rowtype;
begin
    if current_setting('app.ai_company_authorized', true) is distinct from 'true' then
        raise exception 'not authorized';
    end if;

    select * into v_token
      from public.product_download_tokens
     where token_hash = p_token_hash
     for update;
    if not found or v_token.status <> 'active'
       or v_token.expires_at <= now()
       or v_token.download_count >= v_token.max_downloads then
        return null;
    end if;

    select * into v_entitlement
      from public.product_entitlements
     where entitlement_id = v_token.entitlement_id
     for update;
    if not found or v_entitlement.status <> 'active' then
        return null;
    end if;

    select * into v_product
      from public.product_releases
     where product_id = v_entitlement.product_id
       and release_status = 'approved_for_sale';
    if not found then
        return null;
    end if;

    update public.product_download_tokens
       set download_count = download_count + 1,
           last_downloaded_at = now()
     where token_hash = p_token_hash;

    return jsonb_build_object(
        'product_id', v_product.product_id,
        'name', v_product.name,
        'version', v_product.version,
        'artifact_base64', v_product.artifact_base64,
        'sha256', v_product.sha256,
        'artifact_bytes', v_product.artifact_bytes
    );
end;
$function$;

-- PostgREST must call the gate before every request.
alter role authenticator set pgrst.db_pre_request = 'private.check_ai_company_api_key';
notify pgrst, 'reload config';
notify pgrst, 'reload schema';
