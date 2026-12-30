-- 0008_metrics_views.sql 
--
-- Read-only views the dashboard and the weekly report read.
-- Measure, don't rate: numbers only, no scores, thresholds or labels
-- (the one fixed number is the orchestrator skill's own 40-prompt hand-off
-- rule, which #5 asks to measure). Exactly what each view counts, and what
-- it can't, is in docs/metrics.md.
--
-- * Every view is security_invoker, so the base tables' RLS applies: the
--   owner sees everything, another signed-in user sees nothing, anon has
--   no grant at all.
-- * Dates and weeks are SAST (Africa/Johannesburg); weeks start Monday.
-- * Nothing is double-counted. A chat's totals are already "baseline
--   (receipt / session_end) + turns after it" (0004). Where a view needs
--   per-turn detail (model, time, idle gaps) it reads stored turns, plus
--   at most one row per chat for the chat's totals minus its turns: a
--   "chat remainder" under the last model when the baseline covers no
--   stored turn, or a labelled "baseline adjustment" when it does (see
--   private.usage_rows). They add up to the chat's totals exactly.
-- * A compaction is counted once even if an older row was stored under a
--   forked chat too: per boundary uuid the row under the chat that
--   started first is used.
-- * Computed cache-write costs use model_prices by the turn's (UTC) date,
--   as the receiver prices turns, at the long-prompt tier when that tier
--   explains the turn's stored cost.
--
-- Additive: one new table (chat_tickets) and a trigger on chats that keeps
-- it in step with titles. No change to existing tables' columns.

-- ---------------------------------------------------------------------
-- Ticket numbers parsed from chat titles
-- ---------------------------------------------------------------------
create or replace function private.parse_ticket_numbers(p_title text)
returns integer[]
language plpgsql
immutable
set search_path = ''
as $$
declare
  -- Month words. "Mar", "March" and "May" are also ordinary words ("may need
  -- a retry"), so they only count as months when capitalised.
  months text[] := array[
    '(jan(uary)?|feb(ruary)?|apr(il)?|june?|july?|aug(ust)?|sep(t(ember)?)?|oct(ober)?|nov(ember)?|dec(ember)?)', 'gi',
    '(Mar(ch)?|MAR(CH)?|May|MAY)', 'g'];
  y text := '(19|20)[0-9]{2}';
  d text := '[0-9]{1,2}(st|nd|rd|th)?';
  m text;
  f text;
  s text := coalesce(p_title, '');
  prev text;
  hashed integer[];
begin
  -- '#' always marks a ticket, whatever is next to it.
  select array_agg((r[1])::integer) into hashed
    from regexp_matches(s, '#([1-9][0-9]{2,4})(?![0-9A-Za-z_])', 'g') as r;

  -- Numeric dates: 2026-12-06, 2026/12/06, 06-12-2026, 6/12/26, 06.12.2026.
  s := regexp_replace(s, '[0-9]{4}[-/.][0-9]{1,2}[-/.][0-9]{1,2}', ' ', 'g');
  s := regexp_replace(s, '[0-9]{1,2}[-/.][0-9]{1,2}[-/.][0-9]{2,4}', ' ', 'g');
  for i in 1 .. array_length(months, 1) by 2 loop
    m := months[i]; f := months[i + 1];
    -- Day + month (+ year): "6 Dec", "6th December 2026", "6 Dec, 2026".
    s := regexp_replace(s, '\m' || d || '\s+' || m || '\M\.?(\s*,?\s*' || y || '\M)?', ' ', f);
    -- Year + month + day: "2026 Dec 6".
    s := regexp_replace(s, '\m' || y || '\s+' || m || '\M\.?\s+' || d || '\M', ' ', f);
    -- Month + day (+ year): "Dec 6", "Dec 6th, 2026".
    s := regexp_replace(s, '\m' || m || '\M\.?\s+' || d || '\M(\s*,?\s*' || y || '\M)?', ' ', f);
    -- Month + year: "Dec 2026", "December, 2026", "May 2026".
    s := regexp_replace(s, '\m' || m || '\M\.?\s*,?\s*' || y || '\M', ' ', f);
  end loop;
  -- Two numbers joined by '/' are two tickets ("2445/2513"), and so are two
  -- standalone 3-5 digit numbers joined by an ASCII hyphen ("2445-2513").
  -- Dates were removed above; a version's part (2.1.340-2) isn't standalone.
  s := regexp_replace(s, '([0-9])/(?=[0-9])', '\1 ', 'g');
  loop  -- a chain (2445-2513-2600) needs one pass per link
    prev := s;
    s := regexp_replace(s, '(?<![0-9A-Za-z_.:/-])([1-9][0-9]{2,4})-(?=[1-9][0-9]{2,4}(?![0-9A-Za-z_]|[.:/][0-9]))', '\1 ', 'g');
    exit when s = prev;
  end loop;
  -- What's left: 3-5 digit numbers (no leading zero), not glued to letters
  -- or digits, and not part of a version, time or path (2.1.340, 10:30, a/123).
  return coalesce(
    (select array_agg(distinct n order by n)
       from (select unnest(hashed) as n
             union
             select (r[1])::integer
               from regexp_matches(s, '(?<![0-9A-Za-z_.:/-])#?([1-9][0-9]{2,4})(?![0-9A-Za-z_]|[.:/-][0-9])', 'g') as r) x
      where n is not null),
    '{}'::integer[]);
end;
$$;

create table if not exists public.chat_tickets (
  chat_id           uuid primary key references public.chats (id) on delete cascade,
  parsed_from       text,                               -- the title the parse ran on
  parsed_tickets    integer[] not null default '{}',    -- private.parse_ticket_numbers(parsed_from)
  parsed_at         timestamptz not null default now(),
  override_tickets  integer[],                          -- set by hand; wins when not null ('{}' = no tickets)
  override_note     text,
  override_at       timestamptz
);
comment on table public.chat_tickets is
  'Ticket numbers per chat, parsed from its title (kept current by a trigger on chats). Fix a wrong parse by setting override_tickets; it wins over parsed_tickets and survives title changes.';

revoke all on public.chat_tickets from public, anon, authenticated;
grant select on public.chat_tickets to authenticated;
grant all on public.chat_tickets to service_role;
alter table public.chat_tickets enable row level security;
drop policy if exists owner_select on public.chat_tickets;
create policy owner_select on public.chat_tickets
  for select to authenticated using ((select private.is_owner()));

create or replace function private.chat_tickets_sync()
returns trigger
language plpgsql
set search_path = ''
as $$
begin
  insert into public.chat_tickets (chat_id, parsed_from, parsed_tickets, parsed_at)
  values (new.id, new.title, private.parse_ticket_numbers(new.title), now())
  on conflict (chat_id) do update
    set parsed_from = excluded.parsed_from, parsed_tickets = excluded.parsed_tickets, parsed_at = excluded.parsed_at
    where public.chat_tickets.parsed_from is distinct from excluded.parsed_from;
  return null;
end;
$$;

drop trigger if exists chats_chat_tickets_sync on public.chats;
create trigger chats_chat_tickets_sync
  after insert or update of title on public.chats
  for each row execute function private.chat_tickets_sync();

-- Chats that already exist.
insert into public.chat_tickets (chat_id, parsed_from, parsed_tickets)
select c.id, c.title, private.parse_ticket_numbers(c.title) from public.chats c
on conflict (chat_id) do nothing;

revoke all on function private.parse_ticket_numbers(text) from public, anon, authenticated;
revoke all on function private.chat_tickets_sync() from public, anon, authenticated;

-- ---------------------------------------------------------------------
-- Helpers (private: not exposed through the API; authenticated can read
-- them only because the public views below run as the caller)
-- ---------------------------------------------------------------------

-- Price rows as periods. The first row of a model also covers every
-- earlier date, as in private.price_request.
-- long_* is the model's lowest long-prompt tier. private.price_request picks
-- the highest tier a request's prompt is over; the two agree while each
-- model has at most one tier (today: Haiku 5.5 above 100K). A second tier
-- would make the views' "all requests at the tier" check use the lowest one.
create or replace view private.price_periods with (security_invoker = true) as
select mp.model, mp.effective_from,
       case when row_number() over w = 1 then '-infinity'::date else mp.effective_from end as valid_from,
       coalesce(lead(mp.effective_from) over w, 'infinity'::date)                       as valid_to,
       mp.input_usd_per_mtok, mp.output_usd_per_mtok, mp.cache_read_usd_per_mtok,
       mp.cache_write_5m_usd_per_mtok, mp.cache_write_1h_usd_per_mtok,
       lt.input_usd_per_mtok          as long_input_usd_per_mtok,
       lt.output_usd_per_mtok         as long_output_usd_per_mtok,
       lt.cache_read_usd_per_mtok     as long_cache_read_usd_per_mtok,
       lt.cache_write_5m_usd_per_mtok as long_cache_write_5m_usd_per_mtok,
       lt.cache_write_1h_usd_per_mtok as long_cache_write_1h_usd_per_mtok
  from public.model_prices mp
  left join lateral (
    select t.* from public.model_price_tiers t
     where t.model = mp.model and t.effective_from = mp.effective_from
     order by t.above_prompt_tokens limit 1) lt on true
window w as (partition by mp.model order by mp.effective_from);

-- orchestrator = has a child chat; builder = has a parent (and no child);
-- other = neither.
create or replace view private.chat_roles with (security_invoker = true) as
select c.id as chat_id,
       case when exists (select 1 from public.chats ch where ch.parent_chat_id = c.id) then 'orchestrator'
            when c.parent_chat_id is not null then 'builder'
            else 'other' end as role
  from public.chats c;

-- Each compaction once: per boundary uuid, the row under the chat that
-- started first. Fallback keys ('precompact:<offset>') are per chat.
create or replace view private.compactions_once with (security_invoker = true) as
select distinct on (k.once_key) k.id, k.chat_id, k.trigger, k.occurred_at, k.pre_tokens, k.context_window,
       k.model, k.cc_version, k.user_prompts_since_last, k.dedupe_key
  from (select k.*,
               case when k.dedupe_key ~* '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
                    then lower(k.dedupe_key) else k.id::text end as once_key,
               c.first_seen_at as chat_first_seen_at
          from public.compactions k
          join public.chats c on c.id = k.chat_id) k
 order by k.once_key, k.chat_first_seen_at, k.occurred_at, k.id;

-- Every token and dollar once, with a time and a model:
--   'turn'                 a stored turn (hook data), with idle-gap flags
--                          and how its cache writes were priced;
--   'chat_remainder'       a baseline (receipt / session_end) that covers
--                          no stored turn: history only the receipt knows,
--                          at the chat's start, under the chat's last model;
--   'baseline_adjustment'  a baseline that covers stored turns: the
--                          baseline minus those turns (may be negative),
--                          at the baseline's "as of" time, under the label
--                          '(baseline adjustment)' rather than a model.
-- Summed per chat these equal the chat's totals exactly.
create or replace view private.usage_rows with (security_invoker = true) as
with t as (
  select t.id, t.chat_id, t.continuation_of is null as is_prompt,
         coalesce(t.started_at, t.ended_at, t.sent_at) as at,
         t.started_at, coalesce(t.model, 'unknown') as model,
         t.input_tokens, t.output_tokens, t.cache_read_tokens, t.cache_write_5m_tokens, t.cache_write_1h_tokens,
         t.cost_usd, t.long_prompt_requests, t.unpriced_requests,
         max(t.ended_at) over (partition by t.chat_id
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

-- Effective ticket numbers per chat (override wins), one row per ticket,
-- with how many tickets the chat is split across.
create or replace view private.chat_ticket_rows with (security_invoker = true) as
select x.chat_id, x.ticket_number, x.from_override,
       count(*) over (partition by x.chat_id) as shared_with_n
  from (select distinct ct.chat_id, u.n as ticket_number, ct.override_tickets is not null as from_override
          from public.chat_tickets ct
          cross join lateral unnest(coalesce(ct.override_tickets, ct.parsed_tickets)) as u(n)
         where u.n is not null) x;

revoke all on private.price_periods, private.chat_roles, private.compactions_once,
              private.usage_rows, private.chat_ticket_rows
  from public, anon, authenticated;
grant select on private.price_periods, private.chat_roles, private.compactions_once,
                private.usage_rows, private.chat_ticket_rows
  to authenticated, service_role;

-- ---------------------------------------------------------------------
-- 1. v_chat_cost: one row per chat
-- ---------------------------------------------------------------------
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
       (select count(*) from public.turns t where t.chat_id = c.id) as turns_stored,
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

-- ---------------------------------------------------------------------
-- 2. v_orchestrator_run: a chat with children, plus all its descendants
-- ---------------------------------------------------------------------
create or replace view public.v_orchestrator_run with (security_invoker = true) as
with recursive tree as (
  select o.id as orchestrator_id, o.id as chat_id, 0 as depth, array[o.id] as path
    from public.chats o
   where exists (select 1 from public.chats ch where ch.parent_chat_id = o.id)
  union all
  select tr.orchestrator_id, ch.id, tr.depth + 1, tr.path || ch.id
    from tree tr
    join public.chats ch on ch.parent_chat_id = tr.chat_id
   where not ch.id = any (tr.path)
), comp as (
  select k.chat_id, count(*) as n, count(*) filter (where k.trigger = 'auto') as n_auto
    from private.compactions_once k group by k.chat_id
), agg as (
  select tr.orchestrator_id,
         count(*) filter (where tr.depth = 1) as builders,
         count(*) filter (where tr.depth >= 1) as descendants,
         sum(c.cost_usd) filter (where tr.depth = 0) as own_cost_usd,
         coalesce(sum(c.cost_usd) filter (where tr.depth >= 1), 0) as descendants_cost_usd,
         sum(c.cost_usd) as total_cost_usd,
         sum(c.input_tokens) as input_tokens, sum(c.output_tokens) as output_tokens,
         sum(c.cache_read_tokens) as cache_read_tokens,
         sum(c.cache_write_5m_tokens) as cache_write_5m_tokens, sum(c.cache_write_1h_tokens) as cache_write_1h_tokens,
         max(coalesce(c.ended_at, c.last_seen_at)) as run_ended_at,
         coalesce(sum(k.n) filter (where tr.depth = 0), 0) as own_compactions,
         coalesce(sum(k.n_auto) filter (where tr.depth = 0), 0) as own_auto_compactions,
         coalesce(sum(k.n), 0) as run_compactions,
         coalesce(sum(k.n_auto), 0) as run_auto_compactions
    from tree tr
    join public.chats c on c.id = tr.chat_id
    left join comp k on k.chat_id = tr.chat_id
   group by tr.orchestrator_id
)
select o.id as chat_id, o.cli_session_id, o.title, s.name as source,
       o.first_seen_at as started_at, a.run_ended_at,
       extract(epoch from a.run_ended_at - o.first_seen_at)::bigint as wall_seconds,
       (o.first_seen_at at time zone 'Africa/Johannesburg')::date  as day_sast,
       date_trunc('week', o.first_seen_at at time zone 'Africa/Johannesburg')::date as week_sast,
       a.builders, a.descendants,
       a.own_cost_usd, a.descendants_cost_usd, a.total_cost_usd,
       a.input_tokens, a.output_tokens, a.cache_read_tokens, a.cache_write_5m_tokens, a.cache_write_1h_tokens,
       a.own_compactions, a.own_auto_compactions, a.run_compactions, a.run_auto_compactions,
       array(select distinct tk.ticket_number
               from tree tr join private.chat_ticket_rows tk on tk.chat_id = tr.chat_id
              where tr.orchestrator_id = o.id order by tk.ticket_number) as ticket_numbers
  from agg a
  join public.chats o on o.id = a.orchestrator_id
  join public.sources s on s.id = o.source_id;

-- ---------------------------------------------------------------------
-- 3. v_ticket_chat_cost / v_ticket_cost: equal split across a chat's tickets
-- ---------------------------------------------------------------------
create or replace view public.v_ticket_chat_cost with (security_invoker = true) as
select tk.ticket_number, tk.chat_id, c.title, tk.from_override, tk.shared_with_n,
       c.first_seen_at as started_at,
       date_trunc('week', c.first_seen_at at time zone 'Africa/Johannesburg')::date as week_sast,
       c.cost_usd as chat_cost_usd, c.cost_basis,
       c.cost_usd / tk.shared_with_n as cost_usd,
       (c.input_tokens + c.output_tokens + c.cache_read_tokens + c.cache_write_5m_tokens + c.cache_write_1h_tokens)::numeric
         / tk.shared_with_n as total_tokens,
       c.user_turns::numeric / tk.shared_with_n as user_turns
  from private.chat_ticket_rows tk
  join public.chats c on c.id = tk.chat_id;

create or replace view public.v_ticket_cost with (security_invoker = true) as
select v.ticket_number,
       count(*) as chats,
       count(*) filter (where v.shared_with_n > 1) as shared_chats,
       max(v.shared_with_n) as max_shared_with_n,
       sum(v.cost_usd) as cost_usd,
       sum(v.chat_cost_usd) as unsplit_cost_usd,
       sum(v.total_tokens) as total_tokens,
       sum(v.user_turns) as user_turns,
       min(v.started_at) as first_started_at,
       max(v.started_at) as last_started_at
  from public.v_ticket_chat_cost v
 group by v.ticket_number;

-- ---------------------------------------------------------------------
-- 4. v_cache_rebuild (per chat) / v_cache_rebuild_daily (per SAST day)
-- ---------------------------------------------------------------------
create or replace view public.v_cache_rebuild with (security_invoker = true) as
select u.chat_id, c.title, date_trunc('week', c.first_seen_at at time zone 'Africa/Johannesburg')::date as week_sast,
       sum(u.cache_write_5m_tokens) as cache_write_5m_tokens,
       sum(u.cache_write_5m_cost_usd) as cache_write_5m_cost_usd,
       sum(u.cache_write_1h_tokens) as cache_write_1h_tokens,
       sum(u.cache_write_1h_cost_usd) as cache_write_1h_cost_usd,
       case when not bool_or(u.row_kind = 'turn') then 'not split'
            when coalesce(sum(u.cache_write_5m_tokens + u.cache_write_1h_tokens)
                            filter (where u.row_kind <> 'turn'), 0) <> 0 then 'partly split'
            else 'split' end as idle_split,
       count(*) filter (where u.idle_5m) as idle_5m_turns,
       coalesce(sum(u.cache_write_5m_tokens) filter (where u.idle_5m), 0) as idle_5m_tokens,
       coalesce(sum(u.cache_write_5m_cost_usd) filter (where u.idle_5m), 0) as idle_5m_cost_usd,
       count(*) filter (where u.idle_1h) as idle_1h_turns,
       coalesce(sum(u.cache_write_1h_tokens) filter (where u.idle_1h), 0) as idle_1h_tokens,
       coalesce(sum(u.cache_write_1h_cost_usd) filter (where u.idle_1h), 0) as idle_1h_cost_usd,
       coalesce(sum(u.cache_write_5m_tokens) filter (where u.row_kind <> 'turn'), 0) as not_split_5m_tokens,
       coalesce(sum(u.cache_write_1h_tokens) filter (where u.row_kind <> 'turn'), 0) as not_split_1h_tokens,
       count(*) filter (where u.price_basis = 'long_prompt') as long_prompt_turns,
       count(*) filter (where u.price_basis = 'mixed') as mixed_price_turns,
       count(*) filter (where u.price_basis = 'unpriced') as unpriced_turns
  from private.usage_rows u
  join public.chats c on c.id = u.chat_id
 group by u.chat_id, c.title, c.first_seen_at;

create or replace view public.v_cache_rebuild_daily with (security_invoker = true) as
select (u.at at time zone 'Africa/Johannesburg')::date as day_sast,
       sum(u.cache_write_5m_tokens) as cache_write_5m_tokens,
       sum(u.cache_write_5m_cost_usd) as cache_write_5m_cost_usd,
       sum(u.cache_write_1h_tokens) as cache_write_1h_tokens,
       sum(u.cache_write_1h_cost_usd) as cache_write_1h_cost_usd,
       count(*) filter (where u.idle_5m) as idle_5m_turns,
       coalesce(sum(u.cache_write_5m_tokens) filter (where u.idle_5m), 0) as idle_5m_tokens,
       coalesce(sum(u.cache_write_5m_cost_usd) filter (where u.idle_5m), 0) as idle_5m_cost_usd,
       count(*) filter (where u.idle_1h) as idle_1h_turns,
       coalesce(sum(u.cache_write_1h_tokens) filter (where u.idle_1h), 0) as idle_1h_tokens,
       coalesce(sum(u.cache_write_1h_cost_usd) filter (where u.idle_1h), 0) as idle_1h_cost_usd,
       coalesce(sum(u.cache_write_5m_tokens) filter (where u.row_kind <> 'turn'), 0) as not_split_5m_tokens,
       coalesce(sum(u.cache_write_1h_tokens) filter (where u.row_kind <> 'turn'), 0) as not_split_1h_tokens,
       count(*) filter (where u.price_basis = 'long_prompt') as long_prompt_turns,
       count(*) filter (where u.price_basis = 'mixed') as mixed_price_turns,
       count(*) filter (where u.price_basis = 'unpriced') as unpriced_turns
  from private.usage_rows u
 group by (u.at at time zone 'Africa/Johannesburg')::date;

-- ---------------------------------------------------------------------
-- 5. v_compaction_size: one row per auto-compact
-- ---------------------------------------------------------------------
create or replace view public.v_compaction_size with (security_invoker = true) as
select k.id as compaction_id, k.chat_id, k.occurred_at,
       (k.occurred_at at time zone 'Africa/Johannesburg')::date  as day_sast,
       date_trunc('week', k.occurred_at at time zone 'Africa/Johannesburg')::date as week_sast,
       k.cc_version, k.model, k.pre_tokens, k.context_window,
       round(100.0 * k.pre_tokens / nullif(k.context_window, 0), 2) as pct_of_window
  from private.compactions_once k
 where k.trigger = 'auto';

-- ---------------------------------------------------------------------
-- 6. v_prompts_before_compact (per auto-compact) and
--    v_orchestrator_prompt_rule (per orchestrator chat, the 40-prompt rule)
-- ---------------------------------------------------------------------
-- Prompts up to a time T in one chat ("P(T)"), as chats.user_turns counts
-- them:
--   * no baseline: the stored prompt turns that started by T;
--   * T at or after the baseline's "as of" time: the baseline's user_turns
--     plus the prompt turns after it (by the receiver's rule: ended_at, else
--     started_at, else sent_at, after "as of") that started by T;
--   * T before "as of": the stored prompt turns that started by T, but only
--     if the stored prompt turns the baseline covers add up to its
--     user_turns (the hook saw the whole chat up to then); otherwise unknown.
-- A per-compaction count is P(this) - P(previous compaction), unknown if
-- either is.
create or replace view public.v_prompts_before_compact with (security_invoker = true) as
with k as (
  select k.*, lag(k.occurred_at) over (partition by k.chat_id order by k.occurred_at, k.id) as since
    from private.compactions_once k
), x as (
  select k.*, (c.baseline_totals->>'user_turns')::integer as base_turns, c.totals_as_of as base_as_of, n.*
    from k
    join public.chats c on c.id = k.chat_id
    cross join lateral (
      select count(*) as n_turns,
             count(*) filter (where t.continuation_of is null and not t.after_base) as covered_prompts,
             count(*) filter (where t.continuation_of is null and t.st <= k.occurred_at) as turns_to_t,
             count(*) filter (where t.continuation_of is null and t.st <= k.since) as turns_to_s,
             count(*) filter (where t.continuation_of is null and t.after_base and t.st <= k.occurred_at) as after_to_t,
             count(*) filter (where t.continuation_of is null and t.after_base and t.st <= k.since) as after_to_s
        from (select t.continuation_of, coalesce(t.started_at, t.ended_at, t.sent_at) as st,
                     coalesce(coalesce(t.ended_at, t.started_at, t.sent_at) > c.totals_as_of, false) as after_base
                from public.turns t where t.chat_id = k.chat_id) t) n
   where k.trigger = 'auto'
), y as (
  select x.*,
         case when x.base_turns is null then x.turns_to_t
              when x.occurred_at >= x.base_as_of then x.base_turns + x.after_to_t
              when x.covered_prompts = x.base_turns then x.turns_to_t
         end as p_t,
         case when x.since is null then 0
              when x.base_turns is null then x.turns_to_s
              when x.since >= x.base_as_of then x.base_turns + x.after_to_s
              when x.covered_prompts = x.base_turns then x.turns_to_s
         end as p_s,
         x.base_turns is not null and (x.occurred_at >= x.base_as_of or coalesce(x.since >= x.base_as_of, false))
           as uses_base
    from x
), z as (
  select y.*,
         case when y.n_turns = 0 and y.base_turns is null then null else y.p_t - y.p_s end as counted
    from y
)
select z.id as compaction_id, z.chat_id, z.occurred_at,
       date_trunc('week', z.occurred_at at time zone 'Africa/Johannesburg')::date as week_sast,
       z.cc_version, z.model, r.role, z.since,
       z.counted as prompts_counted,
       case when z.counted is null then 'unknown'
            when z.uses_base then 'baseline + turns'
            else 'turns' end as prompts_basis,
       z.user_prompts_since_last as prompts_reported
  from z
  join private.chat_roles r on r.chat_id = z.chat_id;

-- Prompts before the first auto-compact (P(first auto-compact), as above),
-- or the chat's user_turns if it never auto-compacted.
create or replace view public.v_orchestrator_prompt_rule with (security_invoker = true) as
with first_auto as (
  select k.chat_id, min(k.occurred_at) as at
    from private.compactions_once k where k.trigger = 'auto' group by k.chat_id
), o as (
  select c.id as chat_id, c.title, c.first_seen_at, c.user_turns, f.at as first_auto_compact_at,
         (c.baseline_totals->>'user_turns')::integer as base_turns, c.totals_as_of as base_as_of
    from public.chats c
    join private.chat_roles r on r.chat_id = c.id and r.role = 'orchestrator'
    left join first_auto f on f.chat_id = c.id
), n as (
  select o.*, n.*
    from o
    cross join lateral (
      select count(*) as n_turns,
             count(*) filter (where t.continuation_of is null
                                and not coalesce(coalesce(t.ended_at, t.started_at, t.sent_at) > o.base_as_of, false))
               as covered_prompts,
             count(*) filter (where t.continuation_of is null
                                and coalesce(t.started_at, t.ended_at, t.sent_at) <= o.first_auto_compact_at) as turns_to_f,
             count(*) filter (where t.continuation_of is null
                                and coalesce(coalesce(t.ended_at, t.started_at, t.sent_at) > o.base_as_of, false)
                                and coalesce(t.started_at, t.ended_at, t.sent_at) <= o.first_auto_compact_at) as after_to_f
        from public.turns t where t.chat_id = o.chat_id) n
), p as (
  select n.*,
         case when n.first_auto_compact_at is null then n.user_turns
              when n.base_turns is null then case when n.n_turns > 0 then n.turns_to_f end
              when n.first_auto_compact_at >= n.base_as_of then n.base_turns + n.after_to_f
              when n.covered_prompts = n.base_turns then n.turns_to_f
         end as prompts_before,
         case when n.first_auto_compact_at is null then 'chat total'
              when n.base_turns is null then case when n.n_turns > 0 then 'turns' else 'unknown' end
              when n.first_auto_compact_at >= n.base_as_of then 'baseline + turns'
              when n.covered_prompts = n.base_turns then 'turns'
              else 'unknown' end as prompts_basis
    from n
)
select p.chat_id, p.title, p.first_seen_at as started_at,
       date_trunc('week', p.first_seen_at at time zone 'Africa/Johannesburg')::date as week_sast,
       p.first_auto_compact_at,
       p.prompts_before, p.prompts_basis,
       p.prompts_before > 40 as passed_40,
       count(*) filter (where p.prompts_before > 40) over () as orchestrators_passed_40,
       count(p.prompts_before) over () as orchestrators_known,
       (count(*) filter (where p.prompts_before > 40) over ())::numeric
         / nullif(count(p.prompts_before) over (), 0) as share_passed_40
  from p;

-- ---------------------------------------------------------------------
-- 7. v_model_mix: per SAST week x model x role
-- ---------------------------------------------------------------------
create or replace view public.v_model_mix with (security_invoker = true) as
select date_trunc('week', u.at at time zone 'Africa/Johannesburg')::date as week_sast, u.model, r.role,
       count(distinct u.chat_id) as chats,
       sum(u.input_tokens) as input_tokens, sum(u.output_tokens) as output_tokens,
       sum(u.cache_read_tokens) as cache_read_tokens,
       sum(u.cache_write_5m_tokens) as cache_write_5m_tokens, sum(u.cache_write_1h_tokens) as cache_write_1h_tokens,
       sum(u.input_tokens + u.output_tokens + u.cache_read_tokens + u.cache_write_5m_tokens + u.cache_write_1h_tokens)
         as total_tokens,
       sum(u.cost_usd) as cost_usd
  from private.usage_rows u
  join private.chat_roles r on r.chat_id = u.chat_id
 group by date_trunc('week', u.at at time zone 'Africa/Johannesburg')::date, u.model, r.role;

-- ---------------------------------------------------------------------
-- Grants: owner reads through RLS; anon nothing
-- ---------------------------------------------------------------------
revoke all on public.v_chat_cost, public.v_orchestrator_run, public.v_ticket_chat_cost, public.v_ticket_cost,
              public.v_cache_rebuild, public.v_cache_rebuild_daily, public.v_compaction_size,
              public.v_prompts_before_compact, public.v_orchestrator_prompt_rule, public.v_model_mix
  from public, anon, authenticated;
grant select on public.v_chat_cost, public.v_orchestrator_run, public.v_ticket_chat_cost, public.v_ticket_cost,
                public.v_cache_rebuild, public.v_cache_rebuild_daily, public.v_compaction_size,
                public.v_prompts_before_compact, public.v_orchestrator_prompt_rule, public.v_model_mix
  to authenticated, service_role;
