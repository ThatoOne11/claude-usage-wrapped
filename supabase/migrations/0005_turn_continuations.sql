-- 0005_turn_continuations.sql 
--
-- When a chat ends with usage the hook couldn't attach to a prompt, it sends
-- a final `turn` with turn_key '<last prompt uuid>@<offset>' and
-- continuation_of = '<last prompt uuid>'. Its requests, tokens and cost
-- count as usual, but it is not a user turn: chats.user_turns counts only
-- turns with continuation_of null.
--
-- Additive; replaces private.ingest_recompute_totals and private.ingest_apply.

alter table public.turns add column if not exists continuation_of text;
comment on column public.turns.continuation_of is
  'turn_key of the prompt whose leftover usage this row carries; not counted in chats.user_turns.';

-- Chat totals = baseline + turns after it (or all turns, with no baseline).
create or replace function private.ingest_recompute_totals(p_chat_id uuid)
returns void
language plpgsql
set search_path = ''
as $$
declare
  b      jsonb;
  v_asof timestamptz;
  a      record;   -- turns after the baseline
  v_before_cost numeric;
begin
  select c.baseline_totals, c.totals_as_of into b, v_asof
    from public.chats c where c.id = p_chat_id
     for update;   -- serialise concurrent recomputes of one chat

  select coalesce(sum(t.input_tokens), 0) as i, coalesce(sum(t.output_tokens), 0) as o,
         coalesce(sum(t.cache_read_tokens), 0) as cr, coalesce(sum(t.cache_write_5m_tokens), 0) as c5,
         coalesce(sum(t.cache_write_1h_tokens), 0) as c1,
         (count(*) filter (where t.continuation_of is null))::integer as n,
         coalesce(sum(t.cost_usd), 0) as cost
    into a
    from public.turns t
   where t.chat_id = p_chat_id
     and (b is null or coalesce(t.ended_at, t.started_at, t.sent_at) > v_asof);

  if b is null then
    update public.chats c set
      input_tokens = a.i, output_tokens = a.o, cache_read_tokens = a.cr,
      cache_write_5m_tokens = a.c5, cache_write_1h_tokens = a.c1,
      user_turns = a.n, cost_usd = a.cost, cost_basis = 'computed'
    where c.id = p_chat_id;
    return;
  end if;

  if b->>'cost_usd' is null then
    select coalesce(sum(t.cost_usd), 0) into v_before_cost
      from public.turns t
     where t.chat_id = p_chat_id
       and not coalesce(coalesce(t.ended_at, t.started_at, t.sent_at) > v_asof, false);
  end if;

  update public.chats c set
    input_tokens          = coalesce((b->>'input_tokens')::bigint, 0) + a.i,
    output_tokens         = coalesce((b->>'output_tokens')::bigint, 0) + a.o,
    cache_read_tokens     = coalesce((b->>'cache_read_tokens')::bigint, 0) + a.cr,
    cache_write_5m_tokens = coalesce((b->>'cache_write_5m_tokens')::bigint, 0) + a.c5,
    cache_write_1h_tokens = coalesce((b->>'cache_write_1h_tokens')::bigint, 0) + a.c1,
    user_turns            = coalesce((b->>'user_turns')::integer, 0) + a.n,
    context_window        = coalesce((b->>'context_window')::integer, c.context_window),
    cost_usd              = coalesce((b->>'cost_usd')::numeric, v_before_cost) + a.cost,
    cost_basis            = coalesce(b->>'cost_basis', 'computed')
  where c.id = p_chat_id;
end;
$$;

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
                              tool_calls, long_prompt_requests, unpriced_requests, sent_at, continuation_of)
    values (v_chat, v_d->>'turn_key', (v_d->>'turn_index')::integer,
            (v_d->>'started_at')::timestamptz, (v_d->>'ended_at')::timestamptz,
            private.normalize_model(v_model), v_cc, v_i, v_o, v_cr, v_c5, v_c1,
            (v_d->>'context_tokens')::bigint, v_cost, (v_d->>'user_prompt_chars')::integer,
            coalesce((v_d->>'tool_calls')::integer, 0), v_long, v_unpriced, v_sent_at, v_d->>'continuation_of')
    on conflict (chat_id, turn_key) do nothing
    returning id into v_turn;

    if v_turn is not null then
      perform private.ingest_recompute_totals(v_chat);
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
    if private.ingest_set_baseline(v_chat, v_sent_at, (v_d->>'ended_at')::timestamptz,
                                   v_d->'totals', null, null, 'hook') then
      update public.chats c set ended_at = (v_d->>'ended_at')::timestamptz, end_reason = v_d->>'end_reason'
       where c.id = v_chat;
      perform private.ingest_recompute_totals(v_chat);
    end if;

  elsif v_kind = 'receipt' then
    v_chat := private.ingest_chat(p_source_id, v_d, v_sent_at,
                coalesce((v_d->>'last_seen_at')::timestamptz, v_sent_at),
                private.normalize_model(v_d->>'last_model'), coalesce(v_d->>'last_cc_version', v_cc), v_rsource);
    if private.ingest_set_baseline(v_chat, v_sent_at,
         coalesce((v_d->>'last_seen_at')::timestamptz, (v_d->>'ended_at')::timestamptz, v_sent_at),
         v_d->'totals', (v_d->'totals'->>'cost_usd')::numeric, v_d->'totals'->>'cost_basis', 'backfill') then
      perform private.ingest_recompute_totals(v_chat);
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

revoke all on function private.ingest_recompute_totals(uuid) from public, anon, authenticated;
revoke all on function private.ingest_apply(uuid, jsonb) from public, anon, authenticated;
