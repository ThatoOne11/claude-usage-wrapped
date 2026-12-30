-- 0010_subagent_turns.sql
--
-- Subagent requests arrive as usage-only turns on the parent chat:
-- continuation_of set and turn_key 'agent-<agentId>@<message id>' (no other
-- turn key starts with 'agent-': prompt turns are uuids, other
-- continuations '<uuid|start>@<offset>'). That pair is the marker below.
--
-- 1. private.ingest_apply: a subagent turn never moves chat metadata. A
--    run that only releases a subagent turn (e.g. at SessionEnd) was the
--    newest envelope and set chats.last_model to the subagent's model.
-- 2. private.usage_rows: idle detection ("previous turn ended") ignores
--    subagent turns, whose ended_at hid real idle gaps of the main chat.
-- 3. public.v_chat_cost.turns_stored counts main-chat turns only.
-- Tokens and cost of subagent turns stay in every sum.
--
-- Replaces the function and the two views with the same signature and
-- columns (0007, 0008); nothing else changes.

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
  -- #8: a subagent's request, sent as a usage-only turn on its parent chat.
  v_sub     boolean := v_kind = 'turn' and v_d->>'continuation_of' is not null
                       and coalesce(v_d->>'turn_key', '') like 'agent-%';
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
    if v_sub then
      -- Never moves chat metadata (title, cwd, repo, branch, last_model,
      -- last_cc_version, meta_sent_at): a null sent_at keeps every field,
      -- and only the chat identity is passed. Times still widen.
      v_chat := private.ingest_chat(p_source_id,
                  jsonb_build_object('cli_session_id', v_d->>'cli_session_id',
                                     'cloud_session_id', v_d->>'cloud_session_id'),
                  null, coalesce((v_d->>'ended_at')::timestamptz, v_at), null, null, v_rsource);
    else
      v_chat := private.ingest_chat(p_source_id, v_d, v_sent_at,
                  coalesce((v_d->>'ended_at')::timestamptz, v_at), private.normalize_model(v_model), v_cc, v_rsource);
    end if;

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

create or replace view private.usage_rows with (security_invoker = true) as
with t as (
  select t.id, t.chat_id, t.continuation_of is null as is_prompt,
         coalesce(t.started_at, t.ended_at, t.sent_at) as at,
         t.started_at, coalesce(t.model, 'unknown') as model,
         t.input_tokens, t.output_tokens, t.cache_read_tokens, t.cache_write_5m_tokens, t.cache_write_1h_tokens,
         t.cost_usd, t.long_prompt_requests, t.unpriced_requests,
         max(t.ended_at) filter (where not (t.continuation_of is not null and t.turn_key like 'agent-%'))
                         over (partition by t.chat_id
                               order by coalesce(t.started_at, t.ended_at, t.sent_at), t.turn_index, t.id
                               rows between unbounded preceding and 1 preceding) as prev_ended_at
    from public.turns t
), tp as (
  -- Which price explains the turn's stored cost: the standard rate, the
  -- long-prompt tier for every request, or neither ('mixed': requests at
  -- different tiers or models; 'unpriced': no price for the model).
  select t.*,
         case when p.model is null or t.unpriced_requests > 0 then 'unpriced'
              when t.long_prompt_requests = 0
               and abs(t.cost_usd - (t.input_tokens * p.input_usd_per_mtok + t.output_tokens * p.output_usd_per_mtok
                                     + t.cache_read_tokens * p.cache_read_usd_per_mtok
                                     + t.cache_write_5m_tokens * p.cache_write_5m_usd_per_mtok
                                     + t.cache_write_1h_tokens * p.cache_write_1h_usd_per_mtok) / 1000000.0) <= 0.00000001
                then 'standard'
              when t.long_prompt_requests > 0 and p.long_input_usd_per_mtok is not null
               and abs(t.cost_usd - (t.input_tokens * p.long_input_usd_per_mtok + t.output_tokens * p.long_output_usd_per_mtok
                                     + t.cache_read_tokens * p.long_cache_read_usd_per_mtok
                                     + t.cache_write_5m_tokens * p.long_cache_write_5m_usd_per_mtok
                                     + t.cache_write_1h_tokens * p.long_cache_write_1h_usd_per_mtok) / 1000000.0) <= 0.00000001
                then 'long_prompt'
              else 'mixed' end as price_basis,
         p.cache_write_5m_usd_per_mtok as c5_rate, p.cache_write_1h_usd_per_mtok as c1_rate,
         p.long_cache_write_5m_usd_per_mtok as long_c5_rate, p.long_cache_write_1h_usd_per_mtok as long_c1_rate
    from t
    left join private.price_periods p
      on p.model = t.model and (t.at at time zone 'UTC')::date >= p.valid_from and (t.at at time zone 'UTC')::date < p.valid_to
), s as (
  select t.chat_id, sum(t.input_tokens) as i, sum(t.output_tokens) as o, sum(t.cache_read_tokens) as cr,
         sum(t.cache_write_5m_tokens) as c5, sum(t.cache_write_1h_tokens) as c1, sum(t.cost_usd) as cost,
         count(*) filter (where c.baseline_totals is not null
                            and not coalesce(coalesce(t.ended_at, t.started_at, t.sent_at) > c.totals_as_of, false)) as covered
    from public.turns t join public.chats c on c.id = t.chat_id
   group by t.chat_id
), r as (
  select c.id as chat_id,
         case when coalesce(s.covered, 0) > 0 then 'baseline_adjustment' else 'chat_remainder' end as row_kind,
         case when coalesce(s.covered, 0) > 0 then c.totals_as_of else c.first_seen_at end as at,
         case when coalesce(s.covered, 0) > 0 then '(baseline adjustment)' else coalesce(c.last_model, 'unknown') end as model,
         coalesce(c.last_model, 'unknown') as price_model,
         c.input_tokens - coalesce(s.i, 0) as input_tokens,
         c.output_tokens - coalesce(s.o, 0) as output_tokens,
         c.cache_read_tokens - coalesce(s.cr, 0) as cache_read_tokens,
         c.cache_write_5m_tokens - coalesce(s.c5, 0) as cache_write_5m_tokens,
         c.cache_write_1h_tokens - coalesce(s.c1, 0) as cache_write_1h_tokens,
         c.cost_usd - coalesce(s.cost, 0) as cost_usd
    from public.chats c left join s on s.chat_id = c.id
)
select 'turn'::text as row_kind, tp.id as turn_id, tp.chat_id, tp.at, tp.model, tp.is_prompt,
       tp.input_tokens, tp.output_tokens, tp.cache_read_tokens, tp.cache_write_5m_tokens, tp.cache_write_1h_tokens,
       tp.cost_usd, tp.price_basis,
       tp.cache_write_5m_tokens * coalesce(case when tp.price_basis = 'long_prompt' then tp.long_c5_rate else tp.c5_rate end, 0)
         / 1000000.0 as cache_write_5m_cost_usd,
       tp.cache_write_1h_tokens * coalesce(case when tp.price_basis = 'long_prompt' then tp.long_c1_rate else tp.c1_rate end, 0)
         / 1000000.0 as cache_write_1h_cost_usd,
       coalesce(tp.is_prompt and tp.started_at - tp.prev_ended_at > interval '5 minutes', false)  as idle_5m,
       coalesce(tp.is_prompt and tp.started_at - tp.prev_ended_at > interval '60 minutes', false) as idle_1h
  from tp
union all
select r.row_kind, null, r.chat_id, r.at, r.model, false,
       r.input_tokens, r.output_tokens, r.cache_read_tokens, r.cache_write_5m_tokens, r.cache_write_1h_tokens,
       r.cost_usd, 'standard',
       r.cache_write_5m_tokens * coalesce(p.cache_write_5m_usd_per_mtok, 0) / 1000000.0,
       r.cache_write_1h_tokens * coalesce(p.cache_write_1h_usd_per_mtok, 0) / 1000000.0,
       false, false
  from r
  left join private.price_periods p
    on p.model = r.price_model and (r.at at time zone 'UTC')::date >= p.valid_from and (r.at at time zone 'UTC')::date < p.valid_to
 where r.input_tokens <> 0 or r.output_tokens <> 0 or r.cache_read_tokens <> 0
    or r.cache_write_5m_tokens <> 0 or r.cache_write_1h_tokens <> 0 or r.cost_usd <> 0;

create or replace view public.v_chat_cost with (security_invoker = true) as
select c.id as chat_id, c.cli_session_id, c.cloud_session_id, c.title, s.name as source, r.role,
       c.parent_chat_id,
       c.first_seen_at as started_at,
       c.ended_at, c.end_reason, c.last_seen_at,
       extract(epoch from coalesce(c.ended_at, c.last_seen_at) - c.first_seen_at)::bigint as duration_seconds,
       (c.first_seen_at at time zone 'Africa/Johannesburg')::date  as day_sast,
       date_trunc('week', c.first_seen_at at time zone 'Africa/Johannesburg')::date as week_sast,
       c.user_turns,
       c.input_tokens, c.output_tokens, c.cache_read_tokens, c.cache_write_5m_tokens, c.cache_write_1h_tokens,
       c.input_tokens + c.output_tokens + c.cache_read_tokens + c.cache_write_5m_tokens + c.cache_write_1h_tokens
         as total_tokens,
       c.cost_usd, c.cost_basis,
       case when c.baseline_totals is null then 'turns'
            when c.receipt_source = 'backfill' then 'receipt'
            else 'session_end' end as totals_from,
       (select count(*) from public.turns t
         where t.chat_id = c.id and not (t.continuation_of is not null and t.turn_key like 'agent-%')) as turns_stored,
       (select t.context_tokens from public.turns t
         where t.chat_id = c.id and t.context_tokens is not null
         order by coalesce(t.ended_at, t.started_at, t.sent_at) desc, t.turn_index desc limit 1) as chat_size_at_end,
       c.context_window,
       array(select distinct m from (select t.model as m from public.turns t where t.chat_id = c.id
                                     union select c.last_model) x
              where m is not null order by m) as models,
       c.last_model, c.last_cc_version
  from public.chats c
  join public.sources s on s.id = c.source_id
  join private.chat_roles r on r.chat_id = c.id;
