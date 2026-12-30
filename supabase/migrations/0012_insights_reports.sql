-- (weekly insights): the weekly report's table, its own key kind,
-- and the week's numbers the report is written from.
--
-- * public.insights_reports: one row per SAST week (week_start = its Monday).
--   The `insights` Edge Function writes it (service role); the owner reads it
--   on the dashboard through RLS, like every other table here (0001): anon
--   has no grant, another signed-in user sees no rows, nobody but the
--   service role writes.
-- * public.sources.kind: 'ingest' (every existing key) or 'insights'. The
--   ingest function only accepts 'ingest' keys and the insights function
--   only 'insights' keys, so neither key opens the other door. Additive:
--   existing rows default to 'ingest'.
-- * private.insights_week_data(week): that week's numbers and the 4 weeks
--   before, as small JSON, from the metrics views (0008-0011). Numbers only:
--   no chat titles, prompts or transcripts. Executable by service_role only.

alter table public.sources
  add column if not exists kind text not null default 'ingest';
alter table public.sources drop constraint if exists sources_kind_check;
alter table public.sources add constraint sources_kind_check check (kind in ('ingest', 'insights'));

create table if not exists public.insights_reports (
  week_start    date primary key check (extract(isodow from week_start) = 1),
  summary       text not null check (char_length(summary) between 1 and 2000),
  sections      jsonb not null default '[]'::jsonb check (jsonb_typeof(sections) = 'array'),
  suggestions   jsonb not null default '[]'::jsonb check (jsonb_typeof(suggestions) = 'array'),
  model         text check (model is null or char_length(model) <= 100),
  chats_covered integer not null default 0 check (chats_covered >= 0),
  cost_covered  numeric(18,6) not null default 0 check (cost_covered >= 0),
  created_at    timestamptz not null default now(),
  updated_at    timestamptz not null default now()
);
comment on table public.insights_reports is
  'Weekly insights report (#7), one per SAST week starting Monday. Written by the insights Edge Function; owner-only read.';

alter table public.insights_reports enable row level security;
drop policy if exists owner_select on public.insights_reports;
create policy owner_select on public.insights_reports
  for select to authenticated using ((select private.is_owner()));

revoke all on public.insights_reports from public, anon, authenticated;
grant select on public.insights_reports to authenticated;
grant all on public.insights_reports to service_role;

-- ---------------------------------------------------------------------
-- The week's numbers. p_week must be a Monday; weeks are SAST, Monday first,
-- as in every metrics view. Each week:
--   usage (placed by when it happened, as v_model_mix): cost, tokens by type,
--     chats with usage, prompt turns, cost by chat type (role), cache-write
--     cost and idle cache rebuilds (as v_cache_rebuild_daily);
--   chats started that week (as v_chat_cost.week_sast): count, prompts,
--     long chats (more than 40 prompts), chat size at end (middle and max);
--   auto-compacts (v_compaction_size): count, middle and max size before;
--   subagent turns (0010: continuation_of set, turn_key like 'agent-%'):
--     count and cost;
--   orchestrator chats started that week (v_orchestrator_run,
--     v_orchestrator_prompt_rule): count, middle cost with builders, and how
--     many passed 40 prompts before their first auto-compact.
-- For the asked week only: top 5 repos and tickets (chats started that week,
-- by their cost) and top 5 models (usage that week).
-- ---------------------------------------------------------------------
create or replace function private.insights_week_data(p_week date)
returns jsonb
language sql
stable
security invoker
set search_path = ''
as $$
with w as (
  select (p_week - 7 * g)::date as week_start,
         ((p_week - 7 * g)::timestamp at time zone 'Africa/Johannesburg') as t0,
         ((p_week - 7 * g + 7)::timestamp at time zone 'Africa/Johannesburg') as t1
    from generate_series(0, 4) as g
), u as (
  select date_trunc('week', u.at at time zone 'Africa/Johannesburg')::date as week_start, u.*, r.role
    from private.usage_rows u
    join private.chat_roles r on r.chat_id = u.chat_id
   where u.at >= (select min(t0) from w) and u.at < (select max(t1) from w)
), cc as (
  select * from public.v_chat_cost where week_sast between p_week - 28 and p_week
), weeks as (
  select w.week_start, jsonb_build_object(
    'week_start', w.week_start,
    'cost_usd', coalesce((select round(sum(u.cost_usd), 4) from u where u.week_start = w.week_start), 0),
    'tokens', (select jsonb_build_object(
                 'input', coalesce(sum(u.input_tokens), 0), 'output', coalesce(sum(u.output_tokens), 0),
                 'cache_read', coalesce(sum(u.cache_read_tokens), 0),
                 'cache_write_5m', coalesce(sum(u.cache_write_5m_tokens), 0),
                 'cache_write_1h', coalesce(sum(u.cache_write_1h_tokens), 0))
                 from u where u.week_start = w.week_start),
    'chats_with_usage', (select count(distinct u.chat_id) from u where u.week_start = w.week_start),
    'prompt_turns', (select count(*) from u where u.week_start = w.week_start and u.row_kind = 'turn' and u.is_prompt),
    'cost_by_chat_type', (select jsonb_build_object(
                 'orchestrator', coalesce(round(sum(u.cost_usd) filter (where u.role = 'orchestrator'), 4), 0),
                 'builder', coalesce(round(sum(u.cost_usd) filter (where u.role = 'builder'), 4), 0),
                 'other', coalesce(round(sum(u.cost_usd) filter (where u.role = 'other'), 4), 0))
                 from u where u.week_start = w.week_start),
    'cache', (select jsonb_build_object(
                 'write_cost_usd', coalesce(round(sum(u.cache_write_5m_cost_usd + u.cache_write_1h_cost_usd), 4), 0),
                 'idle_5m_turns', count(*) filter (where u.idle_5m),
                 'idle_5m_cost_usd', coalesce(round(sum(u.cache_write_5m_cost_usd) filter (where u.idle_5m), 4), 0),
                 'idle_1h_turns', count(*) filter (where u.idle_1h),
                 'idle_1h_cost_usd', coalesce(round(sum(u.cache_write_1h_cost_usd) filter (where u.idle_1h), 4), 0))
                 from u where u.week_start = w.week_start),
    'chats_started', (select jsonb_build_object(
                 'count', count(*),
                 'prompts', coalesce(sum(cc.user_turns), 0),
                 'cost_usd', coalesce(round(sum(cc.cost_usd), 4), 0),
                 'long_chats_over_40_prompts', count(*) filter (where cc.user_turns > 40),
                 'size_at_end_middle', percentile_disc(0.5) within group (order by cc.chat_size_at_end),
                 'size_at_end_max', max(cc.chat_size_at_end))
                 from cc where cc.week_sast = w.week_start),
    'auto_compacts', (select jsonb_build_object(
                 'count', count(*),
                 'size_before_middle', percentile_disc(0.5) within group (order by k.pre_tokens),
                 'size_before_max', max(k.pre_tokens))
                 from public.v_compaction_size k where k.week_sast = w.week_start),
    'subagents', (select jsonb_build_object('turns', count(*), 'cost_usd', coalesce(round(sum(t.cost_usd), 4), 0))
                 from public.turns t
                where t.continuation_of is not null and t.turn_key like 'agent-%'
                  and coalesce(t.started_at, t.ended_at, t.sent_at) >= w.t0
                  and coalesce(t.started_at, t.ended_at, t.sent_at) < w.t1),
    'orchestrators', (select jsonb_build_object(
                 'count', count(*),
                 'cost_with_builders_middle', round(percentile_cont(0.5) within group (order by o.total_cost_usd)::numeric, 4),
                 'builders_middle', percentile_disc(0.5) within group (order by o.builders),
                 'passed_40_prompts', (select count(*) from public.v_orchestrator_prompt_rule p
                                        where p.week_sast = w.week_start and p.passed_40),
                 'prompt_count_known', (select count(p.prompts_before) from public.v_orchestrator_prompt_rule p
                                         where p.week_sast = w.week_start))
                 from public.v_orchestrator_run o where o.week_sast = w.week_start)
  ) as j
  from w
)
select jsonb_build_object(
  'week_start', p_week,
  'timezone', 'Africa/Johannesburg',
  'weeks', (select jsonb_agg(weeks.j order by weeks.week_start desc) from weeks),
  'top_repos', coalesce((select jsonb_agg(x order by x.cost_usd desc) from (
      select coalesce(cc.repo, '(no repo recorded)') as repo, round(sum(cc.cost_usd), 4) as cost_usd, count(*) as chats
        from cc where cc.week_sast = p_week
       group by coalesce(cc.repo, '(no repo recorded)') order by sum(cc.cost_usd) desc limit 5) x), '[]'::jsonb),
  'top_tickets', coalesce((select jsonb_agg(x order by x.cost_usd desc) from (
      select t.ticket_number, round(sum(t.cost_usd), 4) as cost_usd, count(*) as chats
        from public.v_ticket_chat_cost t where t.week_sast = p_week
       group by t.ticket_number order by sum(t.cost_usd) desc limit 5) x), '[]'::jsonb),
  'top_models', coalesce((select jsonb_agg(x order by x.cost_usd desc) from (
      select u.model, round(sum(u.cost_usd), 4) as cost_usd
        from u where u.week_start = p_week
       group by u.model order by sum(u.cost_usd) desc limit 5) x), '[]'::jsonb)
)
where extract(isodow from p_week) = 1;  -- not a Monday: null
$$;

revoke all on function private.insights_week_data(date) from public, anon, authenticated;
grant execute on function private.insights_week_data(date) to service_role;
