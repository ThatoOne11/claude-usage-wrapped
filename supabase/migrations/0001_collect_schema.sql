-- 0001_collect_schema.sql 
--
-- Schema for recording Claude Code usage: sources, chats, turns,
-- compactions, transcript chunks, the raw ingest log and model prices,
-- plus the private `transcripts` Storage bucket.
--
-- Access model (owner-only read):
--   * anon: no grants and no policies on anything here.
--   * authenticated: SELECT grant, but RLS lets a row through only when
--     auth.uid() is the single owner recorded in private.app_owner.
--   * service_role (the ingest Edge Function): all writes.
--     It bypasses RLS; the explicit grants below are needed because this
--     project was created with automatic API grants OFF.
--
-- Migrations are additive from here on. This file is written to be
-- re-runnable (IF NOT EXISTS / DROP POLICY IF EXISTS / ON CONFLICT).

-- ---------------------------------------------------------------------
-- Owner (not exposed through the API: `private` is not in api.schemas)
-- ---------------------------------------------------------------------
create schema if not exists private;

create table if not exists private.app_owner (
  user_id    uuid primary key references auth.users (id) on delete cascade,
  singleton  boolean not null default true unique check (singleton),
  created_at timestamptz not null default now()
);
comment on table private.app_owner is
  'Exactly one row: the auth user allowed to read usage data. Set once after the Auth user is created.';
alter table private.app_owner enable row level security;

create or replace function private.is_owner()
returns boolean
language sql
stable
security definer
set search_path = ''
as $$
  select exists (
    select 1 from private.app_owner o where o.user_id = (select auth.uid())
  );
$$;

revoke all on schema private from public, anon;
grant usage on schema private to authenticated, service_role;
revoke all on function private.is_owner() from public, anon;
grant execute on function private.is_owner() to authenticated, service_role;
revoke all on private.app_owner from public, anon, authenticated;
grant all on private.app_owner to service_role;

-- ---------------------------------------------------------------------
-- Tables
-- ---------------------------------------------------------------------
create table if not exists public.sources (
  id         uuid primary key default gen_random_uuid(),
  name       text not null unique,          -- laptop, cloud-default, cloud-work, cloud-side, backfill
  key_hash   text not null unique check (key_hash ~ '^[0-9a-f]{64}$'),  -- sha256 hex of the ingest key, never the raw key
  created_at timestamptz not null default now(),
  revoked_at timestamptz
);

create table if not exists public.chats (
  id                       uuid primary key default gen_random_uuid(),
  cli_session_id           text not null unique,
  cloud_session_id         text unique check (cloud_session_id is null or cloud_session_id like 'session\_%'),
  source_id                uuid not null references public.sources (id),
  title                    text,
  parent_cloud_session_id  text,
  parent_chat_id           uuid references public.chats (id) on delete set null,
  repo                     text,
  git_branch               text,
  cwd                      text,
  first_seen_at            timestamptz not null default now(),
  last_seen_at             timestamptz not null default now(),
  ended_at                 timestamptz,
  end_reason               text,
  last_model               text,
  last_cc_version          text,
  input_tokens             bigint not null default 0 check (input_tokens >= 0),
  output_tokens            bigint not null default 0 check (output_tokens >= 0),
  cache_read_tokens        bigint not null default 0 check (cache_read_tokens >= 0),
  cache_write_5m_tokens    bigint not null default 0 check (cache_write_5m_tokens >= 0),
  cache_write_1h_tokens    bigint not null default 0 check (cache_write_1h_tokens >= 0),
  cost_usd                 numeric(14, 6) not null default 0,
  cost_basis               text not null default 'computed' check (cost_basis in ('list', 'computed')),
  context_window           integer,
  user_turns               integer not null default 0 check (user_turns >= 0),
  receipt_source           text not null check (receipt_source in ('hook', 'backfill')),
  receipt_at               timestamptz not null default now()
);
create index if not exists chats_source_id_idx      on public.chats (source_id);
create index if not exists chats_parent_chat_id_idx on public.chats (parent_chat_id);
create index if not exists chats_last_seen_at_idx   on public.chats (last_seen_at desc);

create table if not exists public.turns (
  id                     uuid primary key default gen_random_uuid(),
  chat_id                uuid not null references public.chats (id) on delete cascade,
  turn_key               text not null,           -- the user prompt uuid
  turn_index             integer not null check (turn_index >= 0),
  started_at             timestamptz,
  ended_at               timestamptz,
  model                  text,
  cc_version             text,
  input_tokens           bigint not null default 0 check (input_tokens >= 0),
  output_tokens          bigint not null default 0 check (output_tokens >= 0),
  cache_read_tokens      bigint not null default 0 check (cache_read_tokens >= 0),
  cache_write_5m_tokens  bigint not null default 0 check (cache_write_5m_tokens >= 0),
  cache_write_1h_tokens  bigint not null default 0 check (cache_write_1h_tokens >= 0),
  context_tokens         bigint check (context_tokens >= 0),   -- chat size at end of turn
  cost_usd               numeric(14, 6) not null default 0,
  user_prompt_chars      integer check (user_prompt_chars >= 0),
  tool_calls             integer not null default 0 check (tool_calls >= 0),
  constraint turns_chat_id_turn_key_key unique (chat_id, turn_key)
);

create table if not exists public.compactions (
  id                       uuid primary key default gen_random_uuid(),
  chat_id                  uuid not null references public.chats (id) on delete cascade,
  trigger                  text not null check (trigger in ('auto', 'manual')),
  occurred_at              timestamptz not null,
  pre_tokens               bigint check (pre_tokens >= 0),        -- chat size at that moment
  context_window           integer,
  model                    text,
  cc_version               text,
  user_prompts_since_last  integer check (user_prompts_since_last >= 0),  -- since chat start or last compact
  dedupe_key               text not null,
  constraint compactions_chat_id_dedupe_key_key unique (chat_id, dedupe_key)
);

create table if not exists public.transcript_chunks (
  id               uuid primary key default gen_random_uuid(),
  chat_id          uuid not null references public.chats (id) on delete cascade,
  start_offset     bigint not null check (start_offset >= 0),
  end_offset       bigint not null,
  sha256           text not null check (sha256 ~ '^[0-9a-f]{64}$'),
  object_path      text not null,                -- path inside the `transcripts` bucket
  redaction_count  integer not null default 0 check (redaction_count >= 0),
  created_at       timestamptz not null default now(),
  constraint transcript_chunks_offsets_check check (end_offset > start_offset),
  constraint transcript_chunks_chat_id_start_offset_key unique (chat_id, start_offset)
);

create table if not exists public.ingest_events (
  id               uuid primary key default gen_random_uuid(),
  source_id        uuid not null references public.sources (id),
  kind             text not null,
  idempotency_key  text not null unique,
  received_at      timestamptz not null default now(),
  payload          jsonb not null,               -- already secret-stripped by the receiver
  status           text not null default 'received' check (status in ('received', 'processed', 'failed')),
  error            text
);
create index if not exists ingest_events_source_id_idx   on public.ingest_events (source_id);
create index if not exists ingest_events_received_at_idx on public.ingest_events (received_at desc);

create table if not exists public.model_prices (
  model                        text not null,
  effective_from               date not null,
  input_usd_per_mtok           numeric(10, 4) not null check (input_usd_per_mtok >= 0),
  output_usd_per_mtok          numeric(10, 4) not null check (output_usd_per_mtok >= 0),
  cache_read_usd_per_mtok      numeric(10, 4) not null check (cache_read_usd_per_mtok >= 0),
  cache_write_5m_usd_per_mtok  numeric(10, 4) not null check (cache_write_5m_usd_per_mtok >= 0),
  cache_write_1h_usd_per_mtok  numeric(10, 4) not null check (cache_write_1h_usd_per_mtok >= 0),
  source                       text not null,
  primary key (model, effective_from)
);

-- ---------------------------------------------------------------------
-- Grants (explicit: project has automatic API grants OFF)
-- ---------------------------------------------------------------------
revoke all on public.sources, public.chats, public.turns, public.compactions,
              public.transcript_chunks, public.ingest_events, public.model_prices
  from public, anon, authenticated;
grant select on public.sources, public.chats, public.turns, public.compactions,
                public.transcript_chunks, public.ingest_events, public.model_prices
  to authenticated;
grant all on public.sources, public.chats, public.turns, public.compactions,
             public.transcript_chunks, public.ingest_events, public.model_prices
  to service_role;

-- ---------------------------------------------------------------------
-- RLS: SELECT for the owner only; no write policies (service role only)
-- ---------------------------------------------------------------------
do $$
declare
  t text;
begin
  foreach t in array array['sources', 'chats', 'turns', 'compactions',
                           'transcript_chunks', 'ingest_events', 'model_prices']
  loop
    execute format('alter table public.%I enable row level security', t);
    execute format('drop policy if exists owner_select on public.%I', t);
    execute format(
      'create policy owner_select on public.%I for select to authenticated using ((select private.is_owner()))', t);
  end loop;
end
$$;

-- ---------------------------------------------------------------------
-- Storage: private bucket `transcripts`, owner-only read
-- ---------------------------------------------------------------------
insert into storage.buckets (id, name, public)
values ('transcripts', 'transcripts', false)
on conflict (id) do update set public = false;

drop policy if exists transcripts_owner_select on storage.objects;
create policy transcripts_owner_select on storage.objects
  for select to authenticated
  using (bucket_id = 'transcripts' and (select private.is_owner()));

-- ---------------------------------------------------------------------
-- Model prices
-- Source: Anthropic `claude-api` skill (Claude Code bundled skill 2.1.335),
--   "Current Models (cached: 2026-11-03)" table and shared/models.md for
--   input/output and per-model cache-read prices; shared/prompt-caching.md
--   "Economics" for cache writes (5-minute TTL = 1.25x input, 1-hour TTL =
--   2x input) and the default cache read of 0.1x input where a model has
--   no override (Fable 5.2/5.1 0.025x, Opus 5.5 / Sonnet 5.5 0.05x,
--   Fable 5 $1). Anthropic first-party API list prices, USD per million tokens.
-- Claude Haiku 5.5 is priced for prompts up to 100K tokens; above that the
--   skill lists $0.50 / $2.50, which this table does not model.
-- effective_from = the skill's price snapshot date (2026-11-03).
-- ---------------------------------------------------------------------
insert into public.model_prices
  (model, effective_from, input_usd_per_mtok, output_usd_per_mtok,
   cache_read_usd_per_mtok, cache_write_5m_usd_per_mtok, cache_write_1h_usd_per_mtok, source)
values
  ('claude-fable-5-2',  '2026-11-03',  8.00, 40.00, 0.20, 10.00,  16.00, 'claude-api skill 2.1.335, pricing cached 2026-11-03'),
  ('claude-fable-5-1',  '2026-11-03', 10.00, 50.00, 0.25, 12.50,  20.00, 'claude-api skill 2.1.335, pricing cached 2026-11-03'),
  ('claude-fable-5',    '2026-11-03', 10.00, 50.00, 1.00, 12.50,  20.00, 'claude-api skill 2.1.335, pricing cached 2026-11-03'),
  ('claude-opus-5-5',   '2026-11-03',  4.00, 20.00, 0.20,  5.00,   8.00, 'claude-api skill 2.1.335, pricing cached 2026-11-03'),
  ('claude-opus-5',     '2026-11-03',  5.00, 25.00, 0.50,  6.25,  10.00, 'claude-api skill 2.1.335, pricing cached 2026-11-03'),
  ('claude-opus-4-8',   '2026-11-03',  5.00, 25.00, 0.50,  6.25,  10.00, 'claude-api skill 2.1.335, pricing cached 2026-11-03'),
  ('claude-opus-4-7',   '2026-11-03',  5.00, 25.00, 0.50,  6.25,  10.00, 'claude-api skill 2.1.335, pricing cached 2026-11-03'),
  ('claude-opus-4-6',   '2026-11-03',  5.00, 25.00, 0.50,  6.25,  10.00, 'claude-api skill 2.1.335, pricing cached 2026-11-03'),
  ('claude-sonnet-5-5', '2026-11-03',  2.00, 10.00, 0.10,  2.50,   4.00, 'claude-api skill 2.1.335, pricing cached 2026-11-03'),
  ('claude-sonnet-5',   '2026-11-03',  2.00, 10.00, 0.20,  2.50,   4.00, 'claude-api skill 2.1.335, pricing cached 2026-11-03'),
  ('claude-sonnet-4-6', '2026-11-03',  3.00, 15.00, 0.30,  3.75,   6.00, 'claude-api skill 2.1.335, pricing cached 2026-11-03'),
  ('claude-haiku-5-5',  '2026-11-03',  0.10,  0.50, 0.01,  0.125,  0.20, 'claude-api skill 2.1.335, pricing cached 2026-11-03 (<=100K-token prompt tier)'),
  ('claude-haiku-4-5',  '2026-11-03',  1.00,  5.00, 0.10,  1.25,   2.00, 'claude-api skill 2.1.335, pricing cached 2026-11-03')
on conflict (model, effective_from) do nothing;
