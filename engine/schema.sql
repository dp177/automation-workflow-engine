-- Project 2: durable workflow engine behind a webhook.
create table if not exists webhook_receipts (
  id uuid primary key default gen_random_uuid(),
  provider text not null,
  event_id text not null,             -- provider's own id; the dedup key
  payload jsonb not null,
  received_at timestamptz not null default now(),
  unique (provider, event_id)
);

create table if not exists workflow_runs (
  id uuid primary key default gen_random_uuid(),
  receipt_id uuid not null unique references webhook_receipts(id),
  workflow_version text not null default 'v1',
  status text not null default 'PENDING'
    check (status in ('PENDING','RUNNING','SUCCEEDED','FAILED','DEAD')),
  context jsonb not null default '{}'::jsonb,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);

create table if not exists workflow_steps (
  id uuid primary key default gen_random_uuid(),
  run_id uuid not null references workflow_runs(id),
  step_name text not null,
  ordinal int not null,
  status text not null default 'PENDING'
    check (status in ('PENDING','RUNNING','SUCCEEDED','RETRY_WAIT','DEAD','NEEDS_RECONCILIATION')),
  attempts int not null default 0,
  next_attempt_at timestamptz not null default now(),
  last_error text,
  output jsonb,
  unique (run_id, step_name)
);

create table if not exists step_attempts (
  id bigserial primary key,
  step_id uuid not null references workflow_steps(id),
  attempt int not null,
  started_at timestamptz not null default now(),
  finished_at timestamptz,
  outcome text not null check (outcome in ('SUCCEEDED','FAILED','TIMEOUT')),
  error text,
  duration_ms int
);

create table if not exists crm_contacts (
  id uuid primary key default gen_random_uuid(),
  external_key text not null unique,
  phone text,
  name text,
  created_at timestamptz not null default now()
);

create table if not exists crm_deals (
  id uuid primary key default gen_random_uuid(),
  contact_id uuid not null references crm_contacts(id),
  external_key text not null unique,   -- provider idempotency key: one deal per inbound event
  stage text not null,
  intent text,
  created_at timestamptz not null default now()
);

create table if not exists audit_events (
  id bigserial primary key,
  aggregate_type text not null,
  aggregate_id uuid not null,
  seq int not null,
  event_type text not null,
  actor_type text not null,
  actor_id text not null,
  payload jsonb not null default '{}'::jsonb,
  created_at timestamptz not null default now(),
  unique (aggregate_type, aggregate_id, seq)
);

create or replace function audit_events_append_only() returns trigger as $$
begin
  raise exception 'audit_events is append-only';
end;
$$ language plpgsql;

drop trigger if exists audit_events_no_update on audit_events;
create trigger audit_events_no_update before update or delete on audit_events
  for each row execute function audit_events_append_only();

create index if not exists steps_claim_idx on workflow_steps (status, next_attempt_at, ordinal);

create table if not exists rate_limit_buckets (
  key text primary key,
  tokens numeric not null,
  updated_at timestamptz not null default now()
);
