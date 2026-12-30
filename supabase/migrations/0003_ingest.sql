-- 0003_ingest.sql 
--
-- What the ingest Edge Function needs on top of 0001/0002:
--   * chats.totals_sent_at / chats.meta_sent_at: the envelope sent_at of the
--     totals snapshot / metadata last applied, so an older envelope never
--     overwrites newer values (docs/ingest-contract.md, "Ordering").
--   * turns.long_prompt_requests / turns.unpriced_requests: how each turn
--     was priced.
--   * ingest_events.status gains 'conflict' (same chunk offset, different
--     content: the original is kept).
--   * model_price_tiers: long-prompt prices (Haiku 5.5 above 100K tokens).
--   * private.* functions the Edge Function calls over its direct DB
--     connection (SUPABASE_DB_URL, role postgres). `private` is not an API
--     schema and nothing here is granted to anon / authenticated.
--
-- Additive and re-runnable.

-- ---------------------------------------------------------------------
-- Columns and constraints
-- ---------------------------------------------------------------------
alter table public.chats add column if not exists totals_sent_at timestamptz;
alter table public.chats add column if not exists meta_sent_at   timestamptz;
comment on column public.chats.totals_sent_at is
  'sent_at of the totals snapshot last applied; older snapshots are ignored.';
comment on column public.chats.meta_sent_at is
  'sent_at of the envelope whose metadata (title, cwd, repo, ...) was last applied.';

alter table public.turns add column if not exists long_prompt_requests integer not null default 0;
alter table public.turns add column if not exists unpriced_requests    integer not null default 0;
alter table public.turns drop constraint if exists turns_long_prompt_requests_check;
alter table public.turns add constraint turns_long_prompt_requests_check check (long_prompt_requests >= 0);
alter table public.turns drop constraint if exists turns_unpriced_requests_check;
alter table public.turns add constraint turns_unpriced_requests_check check (unpriced_requests >= 0);

alter table public.ingest_events drop constraint if exists ingest_events_status_check;
alter table public.ingest_events add constraint ingest_events_status_check
  check (status in ('received', 'processed', 'failed', 'conflict'));

create index if not exists chats_parent_cloud_session_id_idx
  on public.chats (parent_cloud_session_id) where parent_chat_id is null;
create index if not exists ingest_events_kind_idx on public.ingest_events (kind);

-- ---------------------------------------------------------------------
-- Long-prompt price tiers
-- A tier applies to one request when its prompt
-- (input + cache_read + cache_write_5m + cache_write_1h) is OVER
-- above_prompt_tokens.
-- ---------------------------------------------------------------------
create table if not exists public.model_price_tiers (
  model                        text not null,
  effective_from               date not null,
  above_prompt_tokens          bigint not null check (above_prompt_tokens > 0),
  input_usd_per_mtok           numeric(10, 4) not null check (input_usd_per_mtok >= 0),
  output_usd_per_mtok          numeric(10, 4) not null check (output_usd_per_mtok >= 0),
  cache_read_usd_per_mtok      numeric(10, 4) not null check (cache_read_usd_per_mtok >= 0),
  cache_write_5m_usd_per_mtok  numeric(10, 4) not null check (cache_write_5m_usd_per_mtok >= 0),
  cache_write_1h_usd_per_mtok  numeric(10, 4) not null check (cache_write_1h_usd_per_mtok >= 0),
  source                       text not null,
  primary key (model, effective_from, above_prompt_tokens),
  foreign key (model, effective_from) references public.model_prices (model, effective_from)
);

revoke all on public.model_price_tiers from public, anon, authenticated;
grant select on public.model_price_tiers to authenticated;
grant all on public.model_price_tiers to service_role;
alter table public.model_price_tiers enable row level security;
drop policy if exists owner_select on public.model_price_tiers;
create policy owner_select on public.model_price_tiers
  for select to authenticated using ((select private.is_owner()));

-- Source: claude-api skill 2.1.335, pricing cached 2026-11-03: Haiku 5.5
-- prompts over 100K tokens are $0.50 input / $2.50 output per MTok. Cache
-- multipliers as in 0001: read 0.1x, 5-min write 1.25x, 1-hour write 2x.
insert into public.model_price_tiers
  (model, effective_from, above_prompt_tokens, input_usd_per_mtok, output_usd_per_mtok,
   cache_read_usd_per_mtok, cache_write_5m_usd_per_mtok, cache_write_1h_usd_per_mtok, source)
values
  ('claude-haiku-5-5', '2026-11-03', 100000, 0.50, 2.50, 0.05, 0.625, 1.00,
   'claude-api skill 2.1.335, pricing cached 2026-11-03 (>100K-token prompt tier)')
on conflict do nothing;

-- ---------------------------------------------------------------------
-- Pricing
-- ---------------------------------------------------------------------
create or replace function private.normalize_model(p_model text)
returns text
language sql
immutable
set search_path = ''
as $$
  select nullif(
    regexp_replace(regexp_replace(lower(btrim(p_model)), '\[[^\]]*\]$', ''), '-[0-9]{8}$', ''),
    '');
$$;

-- Cost of one API request. tier: 'standard', 'long_prompt' or 'unpriced'.
create or replace function private.price_request(
  p_model text, p_at timestamptz,
  p_input bigint, p_output bigint, p_cache_read bigint, p_cache_write_5m bigint, p_cache_write_1h bigint,
  out cost numeric, out tier text)
language plpgsql
stable
set search_path = ''
as $$
declare
  v_model  text := private.normalize_model(p_model);
  v_from   date;
  v_prompt bigint := p_input + p_cache_read + p_cache_write_5m + p_cache_write_1h;
  r        record;
begin
  select mp.effective_from into v_from
    from public.model_prices mp
   where mp.model = v_model and mp.effective_from <= (p_at at time zone 'UTC')::date
   order by mp.effective_from desc limit 1;
  if v_from is null then
    select mp.effective_from into v_from
      from public.model_prices mp where mp.model = v_model
     order by mp.effective_from asc limit 1;
  end if;
  if v_from is null then
    cost := 0; tier := 'unpriced';
    return;
  end if;

  select t.input_usd_per_mtok as i, t.output_usd_per_mtok as o, t.cache_read_usd_per_mtok as cr,
         t.cache_write_5m_usd_per_mtok as c5, t.cache_write_1h_usd_per_mtok as c1
    into r
    from public.model_price_tiers t
   where t.model = v_model and t.effective_from = v_from and v_prompt > t.above_prompt_tokens
   order by t.above_prompt_tokens desc limit 1;
  if found then
    tier := 'long_prompt';
  else
    select mp.input_usd_per_mtok as i, mp.output_usd_per_mtok as o, mp.cache_read_usd_per_mtok as cr,
           mp.cache_write_5m_usd_per_mtok as c5, mp.cache_write_1h_usd_per_mtok as c1
      into r
      from public.model_prices mp where mp.model = v_model and mp.effective_from = v_from;
    tier := 'standard';
  end if;

  cost := (p_input * r.i + p_output * r.o + p_cache_read * r.cr
           + p_cache_write_5m * r.c5 + p_cache_write_1h * r.c1) / 1000000.0;
end;
$$;

-- ---------------------------------------------------------------------
-- Chat lookup / creation (out-of-order safe)
-- ---------------------------------------------------------------------
create or replace function private.ingest_chat(
  p_source_id uuid, p_data jsonb, p_sent_at timestamptz, p_event_at timestamptz,
  p_model text, p_cc_version text, p_receipt_source text)
returns uuid
language plpgsql
set search_path = ''
as $$
declare
  v_cli   text := p_data->>'cli_session_id';
  v_cloud text := p_data->>'cloud_session_id';
  v_id    uuid;
  v_new   boolean := false;
begin
  select c.id into v_id from public.chats c where c.cli_session_id = v_cli;
  if v_id is null and v_cloud is not null then
    select c.id into v_id from public.chats c where c.cloud_session_id = v_cloud;
  end if;

  if v_id is null then
    insert into public.chats (cli_session_id, cloud_session_id, source_id, title, cwd, repo, git_branch,
                              last_model, last_cc_version, first_seen_at, last_seen_at,
                              receipt_source, receipt_at, meta_sent_at)
    values (v_cli, v_cloud, p_source_id, p_data->>'title', p_data->>'cwd', p_data->>'repo',
            p_data->>'git_branch', p_model, p_cc_version, p_event_at, p_event_at,
            p_receipt_source, now(), p_sent_at)
    on conflict do nothing
    returning id into v_id;
    if v_id is null then  -- lost a race: someone else created it
      select c.id into v_id from public.chats c
       where c.cli_session_id = v_cli or (v_cloud is not null and c.cloud_session_id = v_cloud)
       limit 1;
    else
      v_new := true;
    end if;
  end if;

  if not v_new then
    update public.chats c set
      first_seen_at   = least(c.first_seen_at, p_event_at),
      last_seen_at    = greatest(c.last_seen_at, p_event_at),
      cloud_session_id = case
        when c.cloud_session_id is null and v_cloud is not null
             and not exists (select 1 from public.chats o where o.cloud_session_id = v_cloud)
        then v_cloud else c.cloud_session_id end,
      title           = case when p_sent_at >= coalesce(c.meta_sent_at, '-infinity') then coalesce(p_data->>'title', c.title) else c.title end,
      cwd             = case when p_sent_at >= coalesce(c.meta_sent_at, '-infinity') then coalesce(p_data->>'cwd', c.cwd) else c.cwd end,
      repo            = case when p_sent_at >= coalesce(c.meta_sent_at, '-infinity') then coalesce(p_data->>'repo', c.repo) else c.repo end,
      git_branch      = case when p_sent_at >= coalesce(c.meta_sent_at, '-infinity') then coalesce(p_data->>'git_branch', c.git_branch) else c.git_branch end,
      last_model      = case when p_sent_at >= coalesce(c.meta_sent_at, '-infinity') then coalesce(p_model, c.last_model) else c.last_model end,
      last_cc_version = case when p_sent_at >= coalesce(c.meta_sent_at, '-infinity') then coalesce(p_cc_version, c.last_cc_version) else c.last_cc_version end,
      meta_sent_at    = greatest(c.meta_sent_at, p_sent_at)
    where c.id = v_id;
  end if;

  -- Children that arrived before this parent.
  update public.chats ch set parent_chat_id = p.id
    from public.chats p
   where p.id = v_id and p.cloud_session_id is not null
     and ch.parent_cloud_session_id = p.cloud_session_id and ch.parent_chat_id is null;

  return v_id;
end;
$$;

-- Apply a totals snapshot if it is not older than the one already applied.
-- p_totals null = "sums over the chat's turns". Cost: p_cost null = sum of
-- the chat's turn costs (cost_basis 'computed').
create or replace function private.ingest_apply_totals(
  p_chat_id uuid, p_sent_at timestamptz, p_totals jsonb, p_cost numeric, p_cost_basis text,
  p_receipt_source text)
returns boolean
language plpgsql
set search_path = ''
as $$
declare
  s record;
  v_applied boolean;
begin
  select coalesce(sum(t.input_tokens), 0) as i, coalesce(sum(t.output_tokens), 0) as o,
         coalesce(sum(t.cache_read_tokens), 0) as cr, coalesce(sum(t.cache_write_5m_tokens), 0) as c5,
         coalesce(sum(t.cache_write_1h_tokens), 0) as c1, count(*) as n,
         coalesce(sum(t.cost_usd), 0) as cost
    into s
    from public.turns t where t.chat_id = p_chat_id;

  update public.chats c set
    input_tokens          = coalesce((p_totals->>'input_tokens')::bigint, s.i),
    output_tokens         = coalesce((p_totals->>'output_tokens')::bigint, s.o),
    cache_read_tokens     = coalesce((p_totals->>'cache_read_tokens')::bigint, s.cr),
    cache_write_5m_tokens = coalesce((p_totals->>'cache_write_5m_tokens')::bigint, s.c5),
    cache_write_1h_tokens = coalesce((p_totals->>'cache_write_1h_tokens')::bigint, s.c1),
    user_turns            = coalesce((p_totals->>'user_turns')::integer, s.n::integer),
    context_window        = coalesce((p_totals->>'context_window')::integer, c.context_window),
    cost_usd              = coalesce(p_cost, s.cost),
    cost_basis            = case when p_cost is null then 'computed' else coalesce(p_cost_basis, 'computed') end,
    receipt_source        = p_receipt_source,
    receipt_at            = now(),
    totals_sent_at        = p_sent_at
  where c.id = p_chat_id and p_sent_at >= coalesce(c.totals_sent_at, '-infinity');
  v_applied := found;

  -- A computed cost is a sum, which doesn't depend on order: keep it current.
  if not v_applied then
    update public.chats c set cost_usd = s.cost
     where c.id = p_chat_id and c.cost_basis = 'computed' and c.cost_usd is distinct from s.cost;
  end if;
  return v_applied;
end;
$$;

-- ---------------------------------------------------------------------
-- Main entry point. p_env is the validated, secret-stripped envelope
-- (for transcript_chunk without `text`). Returns
--   {"duplicate": true}                                  already seen
--   {"status": "processed", ...}                         stored
--   {"status": "conflict"}                               chunk offset clash
--   {"action": "store_chunk", "event_id", "chat_id"}     caller uploads the
--      chunk, then calls private.ingest_chunk_stored in the same transaction.
-- ---------------------------------------------------------------------
create or replace function private.ingest_apply(p_source_id uuid, p_env jsonb)
returns jsonb
language plpgsql
set search_path = ''
as $$
declare
  v_kind    text := p_env->>'kind';
  v_d       jsonb := p_env->'data';
  v_sent_at timestamptz := (p_env->>'sent_at')::timestamptz;
  v_cc      text := p_env->'client'->>'cc_version';
  v_event   uuid;
  v_chat    uuid;
  v_at      timestamptz;
  v_model   text;
  v_req     jsonb;
  v_price   record;
  v_i bigint := 0; v_o bigint := 0; v_cr bigint := 0; v_c5 bigint := 0; v_c1 bigint := 0;
  v_cost    numeric := 0;
  v_long    integer := 0;
  v_unpriced integer := 0;
  v_turn    uuid;
  v_sha     text;
  v_rsource text := case when v_kind = 'receipt' then 'backfill' else 'hook' end;
begin
  insert into public.ingest_events (source_id, kind, idempotency_key, payload, status)
  values (p_source_id, v_kind, p_env->>'idempotency_key', p_env, 'received')
  on conflict (idempotency_key) do nothing
  returning id into v_event;
  if v_event is null then
    return jsonb_build_object('duplicate', true);
  end if;

  if v_kind = 'turn' then
    v_at := coalesce((v_d->>'started_at')::timestamptz, (v_d->>'ended_at')::timestamptz, v_sent_at);
    v_model := coalesce(v_d->>'model', v_d->'requests'->-1->>'model');
    v_chat := private.ingest_chat(p_source_id, v_d, v_sent_at,
                coalesce((v_d->>'ended_at')::timestamptz, v_at), private.normalize_model(v_model), v_cc, v_rsource);

    for v_req in select * from jsonb_array_elements(v_d->'requests') loop
      select * into v_price from private.price_request(
        v_req->>'model', v_at,
        coalesce((v_req->>'input_tokens')::bigint, 0), coalesce((v_req->>'output_tokens')::bigint, 0),
        coalesce((v_req->>'cache_read_tokens')::bigint, 0), coalesce((v_req->>'cache_write_5m_tokens')::bigint, 0),
        coalesce((v_req->>'cache_write_1h_tokens')::bigint, 0));
      v_i  := v_i  + coalesce((v_req->>'input_tokens')::bigint, 0);
      v_o  := v_o  + coalesce((v_req->>'output_tokens')::bigint, 0);
      v_cr := v_cr + coalesce((v_req->>'cache_read_tokens')::bigint, 0);
      v_c5 := v_c5 + coalesce((v_req->>'cache_write_5m_tokens')::bigint, 0);
      v_c1 := v_c1 + coalesce((v_req->>'cache_write_1h_tokens')::bigint, 0);
      v_cost := v_cost + v_price.cost;
      if v_price.tier = 'long_prompt' then v_long := v_long + 1; end if;
      if v_price.tier = 'unpriced' then v_unpriced := v_unpriced + 1; end if;
    end loop;

    insert into public.turns (chat_id, turn_key, turn_index, started_at, ended_at, model, cc_version,
                              input_tokens, output_tokens, cache_read_tokens, cache_write_5m_tokens,
                              cache_write_1h_tokens, context_tokens, cost_usd, user_prompt_chars,
                              tool_calls, long_prompt_requests, unpriced_requests)
    values (v_chat, v_d->>'turn_key', (v_d->>'turn_index')::integer,
            (v_d->>'started_at')::timestamptz, (v_d->>'ended_at')::timestamptz,
            private.normalize_model(v_model), v_cc, v_i, v_o, v_cr, v_c5, v_c1,
            (v_d->>'context_tokens')::bigint, v_cost, (v_d->>'user_prompt_chars')::integer,
            coalesce((v_d->>'tool_calls')::integer, 0), v_long, v_unpriced)
    on conflict (chat_id, turn_key) do nothing
    returning id into v_turn;

    if v_turn is not null then
      perform private.ingest_apply_totals(v_chat, v_sent_at, null, null, null, 'hook');
      -- Resumed after an end: the chat is live again.
      update public.chats c set ended_at = null, end_reason = null
       where c.id = v_chat and c.ended_at is not null
         and coalesce((v_d->>'started_at')::timestamptz, v_at) > c.ended_at;
    end if;

  elsif v_kind = 'compact' then
    v_chat := private.ingest_chat(p_source_id, v_d, v_sent_at, (v_d->>'occurred_at')::timestamptz,
                private.normalize_model(v_d->>'model'), v_cc, v_rsource);
    insert into public.compactions (chat_id, trigger, occurred_at, pre_tokens, context_window, model,
                                    cc_version, user_prompts_since_last, dedupe_key)
    values (v_chat, v_d->>'trigger', (v_d->>'occurred_at')::timestamptz, (v_d->>'pre_tokens')::bigint,
            (v_d->>'context_window')::integer, private.normalize_model(v_d->>'model'), v_cc,
            (v_d->>'user_prompts_since_last')::integer, v_d->>'dedupe_key')
    on conflict (chat_id, dedupe_key) do nothing;

  elsif v_kind = 'session_end' then
    v_chat := private.ingest_chat(p_source_id, v_d, v_sent_at, (v_d->>'ended_at')::timestamptz,
                null, v_cc, v_rsource);
    if private.ingest_apply_totals(v_chat, v_sent_at, v_d->'totals', null, null, 'hook') then
      update public.chats c set ended_at = (v_d->>'ended_at')::timestamptz, end_reason = v_d->>'end_reason'
       where c.id = v_chat;
    end if;

  elsif v_kind = 'receipt' then
    v_chat := private.ingest_chat(p_source_id, v_d, v_sent_at,
                coalesce((v_d->>'last_seen_at')::timestamptz, v_sent_at),
                private.normalize_model(v_d->>'last_model'), coalesce(v_d->>'last_cc_version', v_cc), v_rsource);
    if private.ingest_apply_totals(v_chat, v_sent_at, v_d->'totals',
         (v_d->'totals'->>'cost_usd')::numeric, v_d->'totals'->>'cost_basis', 'backfill') then
      update public.chats c set
        first_seen_at = least(c.first_seen_at, coalesce((v_d->>'first_seen_at')::timestamptz, c.first_seen_at)),
        ended_at   = coalesce((v_d->>'ended_at')::timestamptz, c.ended_at),
        end_reason = coalesce(v_d->>'end_reason', c.end_reason),
        parent_cloud_session_id = coalesce(v_d->>'parent_cloud_session_id', c.parent_cloud_session_id),
        parent_chat_id = coalesce(
          (select p.id from public.chats p
            where p.cloud_session_id = coalesce(v_d->>'parent_cloud_session_id', c.parent_cloud_session_id)
              and p.id <> c.id),
          c.parent_chat_id)
       where c.id = v_chat;
    end if;

  elsif v_kind = 'transcript_chunk' then
    v_chat := private.ingest_chat(p_source_id, v_d, v_sent_at, v_sent_at, null, v_cc, v_rsource);
    -- Serialise writers of the same (chat, offset) until commit.
    perform pg_advisory_xact_lock(hashtextextended(v_chat::text || ':' || (v_d->>'start_offset'), 0));
    select tc.sha256 into v_sha from public.transcript_chunks tc
     where tc.chat_id = v_chat and tc.start_offset = (v_d->>'start_offset')::bigint;
    if v_sha is null then
      return jsonb_build_object('action', 'store_chunk', 'event_id', v_event, 'chat_id', v_chat);
    elsif v_sha = v_d->>'sha256' then
      update public.ingest_events set status = 'processed', error = 'duplicate_chunk' where id = v_event;
      return jsonb_build_object('duplicate', true);
    else
      update public.ingest_events set status = 'conflict', error = 'chunk_offset_conflict' where id = v_event;
      return jsonb_build_object('status', 'conflict', 'conflict', true);
    end if;

  else
    raise exception 'unknown kind' using errcode = '22023';
  end if;

  update public.ingest_events set status = 'processed' where id = v_event;
  if v_kind = 'turn' and v_turn is null then
    update public.ingest_events set error = 'duplicate_turn' where id = v_event;
    return jsonb_build_object('duplicate', true);
  end if;
  return jsonb_build_object('status', 'processed', 'chat_id', v_chat);
end;
$$;

-- Second half of a transcript_chunk, after the object is in Storage.
create or replace function private.ingest_chunk_stored(
  p_event_id uuid, p_chat_id uuid, p_start bigint, p_end bigint, p_sha256 text,
  p_object_path text, p_redaction_count integer)
returns jsonb
language plpgsql
set search_path = ''
as $$
begin
  insert into public.transcript_chunks (chat_id, start_offset, end_offset, sha256, object_path, redaction_count)
  values (p_chat_id, p_start, p_end, p_sha256, p_object_path, p_redaction_count);
  update public.ingest_events set status = 'processed' where id = p_event_id;
  return jsonb_build_object('status', 'processed', 'chat_id', p_chat_id);
end;
$$;

revoke all on function private.normalize_model(text) from public, anon, authenticated;
revoke all on function private.price_request(text, timestamptz, bigint, bigint, bigint, bigint, bigint) from public, anon, authenticated;
revoke all on function private.ingest_chat(uuid, jsonb, timestamptz, timestamptz, text, text, text) from public, anon, authenticated;
revoke all on function private.ingest_apply_totals(uuid, timestamptz, jsonb, numeric, text, text) from public, anon, authenticated;
revoke all on function private.ingest_apply(uuid, jsonb) from public, anon, authenticated;
revoke all on function private.ingest_chunk_stored(uuid, uuid, bigint, bigint, text, text, integer) from public, anon, authenticated;
