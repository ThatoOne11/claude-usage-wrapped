-- 0007_compaction_dedupe_across_chats.sql 
--
-- The same compaction was stored twice: once under a chat and once under
-- the chat resumed / forked from it. The forked transcript repeats the
-- parent's lines, so the hook re-sends the parent's compact_boundary with
-- the new session id, and the old unique key (chat_id, dedupe_key) let it
-- through.
--
-- Now a compaction whose dedupe_key is a boundary uuid is stored once
-- across all chats (this app has one owner, so "all chats of the owner" is
-- all chats). The first row stored is kept; a repeat is not stored, its
-- ingest event is marked processed with error 'duplicate_compaction', and
-- the reply is {"duplicate": true} (same shape as a duplicate turn or
-- chunk). A repeat under the same chat now gets the same reply instead of
-- a silent "processed".
--
-- No unique index on dedupe_key alone: the live database already holds one
-- duplicate pair, which the owner removes by hand, and the
-- hook's fallback key 'precompact:<offset>' is only unique per chat.
-- Turns are not affected: a forked chat's turn keys were checked (7 Dec,
-- 0 prompt ids in more than one chat).
--
-- Additive; replaces private.ingest_apply.

create index if not exists compactions_dedupe_key_idx on public.compactions (lower(dedupe_key));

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
  v_comp    uuid;
  v_global  boolean := false;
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
      -- Resumed after an end: the chat is live again. A continuation turn
      -- (late-flushed usage) never reopens a chat.
      update public.chats c set ended_at = null, end_reason = null
       where c.id = v_chat and c.ended_at is not null and v_d->>'continuation_of' is null
         and coalesce((v_d->>'started_at')::timestamptz, v_at) > c.ended_at;
    end if;

  elsif v_kind = 'compact' then
    v_chat := private.ingest_chat(p_source_id, v_d, v_sent_at, (v_d->>'occurred_at')::timestamptz,
                private.normalize_model(v_d->>'model'), v_cc, v_rsource);
    -- #9: a boundary uuid names one compaction wherever it appears. A
    -- resumed / forked chat's transcript repeats its parent's lines, so the
    -- hook sends the parent's compact_boundary again under the new session.
    -- Keep the first row stored (under any chat) and drop the repeat.
    -- Only uuid keys are global: the hook's fallback key
    -- ('precompact:<byte offset>') is per chat, so it keeps the per-chat
    -- unique constraint only. The lock serialises two chats sending the
    -- same boundary at once.
    v_global := (v_d->>'dedupe_key') ~* '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$';
    if v_global then
      perform pg_advisory_xact_lock(hashtextextended('compact:' || lower(v_d->>'dedupe_key'), 0));
    end if;
    if not (v_global and exists (
              select 1 from public.compactions c where lower(c.dedupe_key) = lower(v_d->>'dedupe_key'))) then
      insert into public.compactions (chat_id, trigger, occurred_at, pre_tokens, context_window, model,
                                      cc_version, user_prompts_since_last, dedupe_key)
      values (v_chat, v_d->>'trigger', (v_d->>'occurred_at')::timestamptz, (v_d->>'pre_tokens')::bigint,
              (v_d->>'context_window')::integer, private.normalize_model(v_d->>'model'), v_cc,
              (v_d->>'user_prompts_since_last')::integer, v_d->>'dedupe_key')
      on conflict (chat_id, dedupe_key) do nothing
      returning id into v_comp;
    end if;
    if v_comp is null then
      update public.ingest_events set status = 'processed', error = 'duplicate_compaction' where id = v_event;
      return jsonb_build_object('duplicate', true);
    end if;

  elsif v_kind = 'session_end' then
    v_chat := private.ingest_chat(p_source_id, v_d, v_sent_at, (v_d->>'ended_at')::timestamptz,
                null, v_cc, v_rsource);
    if private.ingest_set_baseline(v_chat, v_sent_at, (v_d->>'ended_at')::timestamptz,
                                   v_d->'totals', null, null, 'hook') then
      -- A late session_end (e.g. retried from the hook's queue) must not
      -- mark a chat that was resumed after it as ended.
      update public.chats c set ended_at = (v_d->>'ended_at')::timestamptz, end_reason = v_d->>'end_reason'
       where c.id = v_chat
         and not exists (
           select 1 from public.turns t
            where t.chat_id = v_chat and t.continuation_of is null
              and coalesce(t.started_at, t.ended_at, t.sent_at) > (v_d->>'ended_at')::timestamptz);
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

revoke all on function private.ingest_apply(uuid, jsonb) from public, anon, authenticated;
