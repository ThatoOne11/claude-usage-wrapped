-- (dashboard): two read additions the dashboard needs.
-- * v_chat_cost gains `repo` (appended last, so every existing column keeps
--   its place and the views that read it are untouched). Laptop chats don't
--   send a repo yet, so it is often null.
-- * v_chat_size_series: one row per stored turn that reported a context size,
--   for the Size tab's "how this chat grew" line. Subagent turns (0010:
--   continuation_of set and turn_key like 'agent-%') are left out: their
--   context is the subagent's, not the chat's.
-- Both are security_invoker, so the base tables' RLS applies: the owner in
-- private.app_owner sees rows, any other signed-in user sees none, and anon
-- has no grant at all.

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
       c.last_model, c.last_cc_version,
       c.repo
  from public.chats c
  join public.sources s on s.id = c.source_id
  join private.chat_roles r on r.chat_id = c.id;

create or replace view public.v_chat_size_series with (security_invoker = true) as
select t.chat_id,
       coalesce(t.ended_at, t.started_at, t.sent_at) as at,
       t.turn_index,
       t.context_tokens,
       t.continuation_of is null as is_prompt
  from public.turns t
 where t.context_tokens is not null
   and coalesce(t.ended_at, t.started_at, t.sent_at) is not null
   and not (t.continuation_of is not null and t.turn_key like 'agent-%');

revoke all on public.v_chat_cost, public.v_chat_size_series from public, anon, authenticated;
grant select on public.v_chat_cost, public.v_chat_size_series to authenticated, service_role;
