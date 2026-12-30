-- metrics views on a fixed fixture, exact numbers.
--
-- Fixture (prices: Opus 5.5 cache write 5m $5 / 1h $8 per MTok, output $20;
-- Sonnet 5.5 output $10):
--   O  orchestrator, "… Feedback 6 Dec · Quick wins: 2445 2513", Mon 30 Nov
--      06:00-12:00Z, 5 Opus turns (idle gaps 4m, 6m, 59m, 61m), two
--      auto-compacts (cc 2.1.330 at 80%, 2.1.340 at 90%), cost $10.64.
--   B1 builder of O, "#2274 duplicate entry", 1 Sonnet turn $1.00; it also
--      holds a copy of O's first compaction (stored before #9).
--   B2 builder of O, "Release 2026-12-06 notes 3141", 1 Sonnet turn $2.00.
--   B3 builder of O, "Dec 2026 retro", receipt only ($3.00 list, 45 prompts,
--      100K 5m cache writes), and itself the parent of
--   G  "G helper", 1 Sonnet turn $0.25.
--   X  other, "Store 512 checkout", sent through the receiver: a $2.00 list
--      receipt plus two Opus turns after it, at Sun 6 Dec 23:30 SAST ($1.00)
--      and Mon 7 Dec 00:30 SAST ($0.20). Its tickets are overridden to 777.
-- Total cost: 10.64 + 1 + 2 + 3 + 0.25 + 3.2 = $20.09.
begin;
create extension if not exists pgtap with schema extensions;
select plan(53);

insert into auth.users (id, aud, role, email) values
  ('00000000-0000-4000-8000-0000000005a0', 'authenticated', 'authenticated', 'owner5@test.local'),
  ('00000000-0000-4000-8000-0000000005b0', 'authenticated', 'authenticated', 'other5@test.local');
insert into private.app_owner (user_id) values ('00000000-0000-4000-8000-0000000005a0');
insert into public.sources (id, name, key_hash)
values ('10000000-0000-4000-8000-000000000005', 'laptop', repeat('5', 64));

insert into public.chats (id, cli_session_id, source_id, title, parent_chat_id, first_seen_at, last_seen_at,
                          ended_at, end_reason, last_model, input_tokens, output_tokens, cache_read_tokens,
                          cache_write_5m_tokens, cache_write_1h_tokens, cost_usd, cost_basis, context_window,
                          user_turns, receipt_source, baseline_totals, totals_as_of)
values
  ('50000000-0000-4000-8000-000000000001', 'o-5', '10000000-0000-4000-8000-000000000005',
   'Orchestrator · Feedback 6 Dec · Quick wins: 2445 2513', null,
   '2026-11-30T06:00Z', '2026-11-30T12:00Z', '2026-11-30T12:00Z', 'other', 'claude-opus-5-5',
   0, 0, 0, 2000000, 80000, 10.64, 'computed', 200000, 5, 'hook', null, null),
  ('50000000-0000-4000-8000-000000000002', 'b1-5', '10000000-0000-4000-8000-000000000005',
   '#2274 duplicate entry', '50000000-0000-4000-8000-000000000001',
   '2026-11-30T09:00Z', '2026-11-30T09:10Z', '2026-11-30T09:10Z', 'other', 'claude-sonnet-5-5',
   0, 100000, 0, 0, 0, 1.00, 'computed', null, 1, 'hook', null, null),
  ('50000000-0000-4000-8000-000000000003', 'b2-5', '10000000-0000-4000-8000-000000000005',
   'Release 2026-12-06 notes 3141', '50000000-0000-4000-8000-000000000001',
   '2026-11-30T10:00Z', '2026-11-30T10:05Z', '2026-11-30T10:05Z', 'other', 'claude-sonnet-5-5',
   0, 200000, 0, 0, 0, 2.00, 'computed', null, 1, 'hook', null, null),
  ('50000000-0000-4000-8000-000000000004', 'b3-5', '10000000-0000-4000-8000-000000000005',
   'Dec 2026 retro', '50000000-0000-4000-8000-000000000001',
   '2026-11-30T11:00Z', '2026-11-30T11:30Z', '2026-11-30T11:30Z', 'other', 'claude-opus-5-5',
   0, 0, 0, 100000, 0, 3.00, 'list', null, 45, 'backfill', '{"cost_usd": 3.0, "cost_basis": "list"}', '2026-11-30T11:30Z'),
  ('50000000-0000-4000-8000-000000000005', 'g-5', '10000000-0000-4000-8000-000000000005',
   'G helper', '50000000-0000-4000-8000-000000000004',
   '2026-11-30T11:10Z', '2026-11-30T11:12Z', '2026-11-30T11:12Z', 'other', 'claude-sonnet-5-5',
   0, 25000, 0, 0, 0, 0.25, 'computed', null, 1, 'hook', null, null);

insert into public.turns (chat_id, turn_key, turn_index, started_at, ended_at, model, output_tokens,
                          cache_write_5m_tokens, cache_write_1h_tokens, context_tokens, cost_usd)
values
  -- O: gaps after the previous turn's end: -, 4m, 6m, 59m, 61m
  ('50000000-0000-4000-8000-000000000001', 'o-t1', 0, '2026-11-30T06:00Z', '2026-11-30T06:02Z', 'claude-opus-5-5', 0, 1000000,     0,  50000, 5.00),
  ('50000000-0000-4000-8000-000000000001', 'o-t2', 1, '2026-11-30T06:06Z', '2026-11-30T06:08Z', 'claude-opus-5-5', 0,  100000,     0,   null, 0.50),
  ('50000000-0000-4000-8000-000000000001', 'o-t3', 2, '2026-11-30T06:14Z', '2026-11-30T06:15Z', 'claude-opus-5-5', 0,  200000, 10000,   null, 1.08),
  ('50000000-0000-4000-8000-000000000001', 'o-t4', 3, '2026-11-30T07:14Z', '2026-11-30T07:16Z', 'claude-opus-5-5', 0,  300000, 20000,   null, 1.66),
  ('50000000-0000-4000-8000-000000000001', 'o-t5', 4, '2026-11-30T08:17Z', '2026-11-30T08:20Z', 'claude-opus-5-5', 0,  400000, 50000, 120000, 2.40),
  ('50000000-0000-4000-8000-000000000002', 'b1-t1', 0, '2026-11-30T09:00Z', '2026-11-30T09:10Z', 'claude-sonnet-5-5', 100000, 0, 0, null, 1.00),
  ('50000000-0000-4000-8000-000000000003', 'b2-t1', 0, '2026-11-30T10:00Z', '2026-11-30T10:05Z', 'claude-sonnet-5-5', 200000, 0, 0, null, 2.00),
  ('50000000-0000-4000-8000-000000000005', 'g-t1',  0, '2026-11-30T11:10Z', '2026-11-30T11:12Z', 'claude-sonnet-5-5',  25000, 0, 0, null, 0.25);

insert into public.compactions (chat_id, trigger, occurred_at, pre_tokens, context_window, model, cc_version,
                                user_prompts_since_last, dedupe_key)
values
  ('50000000-0000-4000-8000-000000000001', 'auto', '2026-11-30T07:00Z', 160000, 200000, 'claude-opus-5-5', '2.1.330', 3,
   'aaaaaaaa-0000-4000-8000-000000000001'),
  ('50000000-0000-4000-8000-000000000001', 'auto', '2026-11-30T08:30Z', 180000, 200000, 'claude-opus-5-5', '2.1.340', 2,
   'aaaaaaaa-0000-4000-8000-000000000002'),
  -- the same boundary stored again under a forked chat (pre-#9 data)
  ('50000000-0000-4000-8000-000000000002', 'auto', '2026-11-30T07:00Z', 160000, 200000, 'claude-opus-5-5', '2.1.330', 3,
   'aaaaaaaa-0000-4000-8000-000000000001');

-- X: a receipt and two later turns, through the receiver.
select private.ingest_apply('10000000-0000-4000-8000-000000000005',
  '{"v":1,"kind":"receipt","idempotency_key":"receipt:x-5:1","sent_at":"2026-12-07T08:00:00Z","client":{},
    "data":{"cli_session_id":"x-5","title":"Store 512 checkout","first_seen_at":"2026-12-06T18:00:00Z",
            "last_seen_at":"2026-12-06T20:00:00Z","last_model":"claude-opus-5-5",
            "totals":{"input_tokens":0,"output_tokens":100000,"cache_read_tokens":0,"cache_write_5m_tokens":0,
                      "cache_write_1h_tokens":0,"user_turns":10,"cost_usd":2.0,"cost_basis":"list"}}}');
select private.ingest_apply('10000000-0000-4000-8000-000000000005',
  '{"v":1,"kind":"turn","idempotency_key":"turn:x-5:x-t1","sent_at":"2026-12-06T21:31:00Z","client":{},
    "data":{"cli_session_id":"x-5","turn_key":"x-t1","turn_index":10,
            "started_at":"2026-12-06T21:30:00Z","ended_at":"2026-12-06T21:31:00Z",
            "requests":[{"model":"claude-opus-5-5","output_tokens":50000}]}}');
select private.ingest_apply('10000000-0000-4000-8000-000000000005',
  '{"v":1,"kind":"turn","idempotency_key":"turn:x-5:x-t2","sent_at":"2026-12-06T22:31:00Z","client":{},
    "data":{"cli_session_id":"x-5","turn_key":"x-t2","turn_index":11,
            "started_at":"2026-12-06T22:30:00Z","ended_at":"2026-12-06T22:31:00Z",
            "requests":[{"model":"claude-opus-5-5","output_tokens":10000}]}}');
update public.chat_tickets set override_tickets = '{777}', override_note = 'test override', override_at = now()
 where chat_id = (select id from public.chats where cli_session_id = 'x-5');

-- Ticket parse (as postgres) --------------------------------------------------
select is(private.parse_ticket_numbers('Feedback 6 Dec · Quick wins: 2445 2513'), '{2445,2513}'::integer[],
  'parse: "Feedback 6 Dec · Quick wins: 2445 2513" gives 2445 and 2513, not 6');
select is(private.parse_ticket_numbers('#2274 duplicate entry'), '{2274}'::integer[], 'parse: "#2274 duplicate entry" gives 2274');
select is(private.parse_ticket_numbers('2026-12-06 hotfix 1234'), '{1234}'::integer[], 'parse: an ISO date is ignored');
select is(private.parse_ticket_numbers('Dec 2026 retro 512, May 2026'), '{512}'::integer[],
  'parse: a year next to a month name is ignored');
select is(private.parse_ticket_numbers('6 Dec 2026 2445 and Dec 6, 2026: 31415'), '{2445,31415}'::integer[],
  'parse: day-month-year dates are ignored, the numbers after them kept');
select is(private.parse_ticket_numbers('v2.1.340 bump, migration 0007, 10:30, #1–#3, 123456, 99, x1234'), '{}'::integer[],
  'parse: versions, leading zeros, times, 1-2 and 6+ digit numbers and glued numbers are ignored');
select is(private.parse_ticket_numbers(null), '{}'::integer[], 'parse: no title, no tickets');

-- Everything below reads as the owner (RLS on, through the views) ----------------
set local role authenticated;
set local request.jwt.claims to '{"sub":"00000000-0000-4000-8000-0000000005a0","role":"authenticated"}';

-- 1. v_chat_cost
select is((select row(round(cost_usd, 4), cost_basis, totals_from, user_turns, duration_seconds, chat_size_at_end,
                      models, role, source, cache_write_5m_tokens, cache_write_1h_tokens, total_tokens, turns_stored,
                      day_sast, week_sast)::text
             from public.v_chat_cost where cli_session_id = 'o-5'),
  row(10.6400, 'computed', 'turns', 5, 21600, 120000, '{claude-opus-5-5}'::text[], 'orchestrator', 'laptop',
      2000000, 80000, 2080000, 5, '2026-11-30'::date, '2026-11-30'::date)::text,
  'v_chat_cost: the orchestrator''s cost, tokens, turns, duration, size at end, model, role and source');
select is((select row(round(cost_usd, 4), cost_basis, totals_from, user_turns, output_tokens, turns_stored, role)::text
             from public.v_chat_cost where cli_session_id = 'x-5'),
  row(3.2000, 'list', 'receipt', 12, 160000, 2, 'other')::text,
  'v_chat_cost: a chat with a receipt and hook turns counts the receipt once plus the turns after it');
select is((select row(round(cost_usd, 4), cost_basis, totals_from, role, chat_size_at_end, turns_stored)::text
             from public.v_chat_cost where cli_session_id = 'b3-5'),
  row(3.0000, 'list', 'receipt', 'orchestrator', null::bigint, 0)::text,
  'v_chat_cost: a receipt-only chat with a child is an orchestrator with no size at end');
select is((select row(count(*), round(sum(cost_usd), 4))::text from public.v_chat_cost),
  row(6, 20.0900)::text, 'v_chat_cost: 6 chats, $20.09 in all');

-- 2. v_orchestrator_run
select is((select row(builders, descendants, round(own_cost_usd, 4), round(descendants_cost_usd, 4),
                      round(total_cost_usd, 4), wall_seconds, own_compactions, own_auto_compactions,
                      run_compactions, run_auto_compactions, ticket_numbers, cache_write_5m_tokens)::text
             from public.v_orchestrator_run where cli_session_id = 'o-5'),
  row(3, 4, 10.6400, 6.2500, 16.8900, 21600, 2, 2, 2, 2, '{2274,2445,2513,3141}'::integer[], 2100000)::text,
  'v_orchestrator_run: 3 builders, 4 descendants (recursive), own + descendants cost, wall time, compactions once, tickets');
select is((select row(builders, descendants, round(total_cost_usd, 4), wall_seconds, ticket_numbers)::text
             from public.v_orchestrator_run where cli_session_id = 'b3-5'),
  row(1, 1, 3.2500, 1800, '{}'::integer[])::text, 'v_orchestrator_run: a nested orchestrator gets its own row');
select is((select count(*)::int from public.v_orchestrator_run), 2, 'v_orchestrator_run: only chats with children');

-- 3. tickets
select is((select parsed_tickets from public.chat_tickets ct join public.chats c on c.id = ct.chat_id where c.cli_session_id = 'o-5'),
  '{2445,2513}'::integer[], 'chat_tickets: a new chat''s title is parsed on insert');
select is((select array_agg(ticket_number order by ticket_number) from public.v_ticket_cost),
  '{777,2274,2445,2513,3141}'::integer[], 'v_ticket_cost: the override (777) wins over the parse (512)');
select is((select row(chats, shared_chats, max_shared_with_n, round(cost_usd, 4), round(unsplit_cost_usd, 4), round(total_tokens, 4))::text
             from public.v_ticket_cost where ticket_number = 2445),
  row(1, 1, 2, 5.3200, 10.6400, 1040000.0000)::text,
  'v_ticket_cost: a two-ticket chat is split equally');
select is((select row(shared_with_n, round(cost_usd, 4), from_override)::text from public.v_ticket_chat_cost where ticket_number = 2513),
  row(2, 5.3200, false)::text, 'v_ticket_chat_cost: shared_with_n shows the split');
select is((select row(round(cost_usd, 4), from_override)::text from public.v_ticket_chat_cost where ticket_number = 777),
  row(3.2000, true)::text, 'v_ticket_chat_cost: an override row carries the whole chat when it is the only ticket');
select is((select row(round(cost_usd, 4), shared_with_n)::text from public.v_ticket_chat_cost where ticket_number = 2274),
  row(1.0000, 1)::text, 'v_ticket_chat_cost: a single-ticket chat is not split');

-- 4. cache rebuilds
select is((select row(v.cache_write_5m_tokens, round(v.cache_write_5m_cost_usd, 4), v.cache_write_1h_tokens,
                      round(v.cache_write_1h_cost_usd, 4), idle_split, idle_5m_turns, idle_5m_tokens,
                      round(idle_5m_cost_usd, 4), idle_1h_turns, idle_1h_tokens, round(idle_1h_cost_usd, 4))::text
             from public.v_cache_rebuild v join public.chats c on c.id = v.chat_id where c.cli_session_id = 'o-5'),
  row(2000000, 10.0000, 80000, 0.6400, 'split', 3, 900000, 4.5000, 1, 50000, 0.4000)::text,
  'v_cache_rebuild: 5m / 1h split; idle = more than 5 min (6m, 59m, 61m) / 60 min (61m) after the previous turn');
select is((select row(v.cache_write_5m_tokens, round(v.cache_write_5m_cost_usd, 4), idle_split, idle_5m_turns,
                      not_split_5m_tokens)::text
             from public.v_cache_rebuild v join public.chats c on c.id = v.chat_id where c.cli_session_id = 'b3-5'),
  row(100000, 0.5000, 'not split', 0, 100000)::text, 'v_cache_rebuild: a receipt-only chat is "not split"');
select is((select row(cache_write_5m_tokens, round(cache_write_5m_cost_usd, 4), cache_write_1h_tokens,
                      round(cache_write_1h_cost_usd, 4), idle_5m_turns, idle_5m_tokens, round(idle_5m_cost_usd, 4),
                      idle_1h_turns, idle_1h_tokens, round(idle_1h_cost_usd, 4), not_split_5m_tokens)::text
             from public.v_cache_rebuild_daily where day_sast = '2026-11-30'),
  row(2100000, 10.5000, 80000, 0.6400, 3, 900000, 4.5000, 1, 50000, 0.4000, 100000)::text,
  'v_cache_rebuild_daily: per SAST day, with the receipt''s writes as not split');
select is((select count(*)::int from public.v_cache_rebuild), 6, 'v_cache_rebuild: one row per chat');

-- 5. compaction size
select is((select array_agg(row(cc_version, model, pre_tokens, context_window, pct_of_window)::text order by occurred_at)
             from public.v_compaction_size),
  array[row('2.1.330', 'claude-opus-5-5', 160000, 200000, 80.00)::text,
        row('2.1.340', 'claude-opus-5-5', 180000, 200000, 90.00)::text],
  'v_compaction_size: two auto-compacts on two versions, % of window; the forked copy is not counted');
select is((select c.cli_session_id from public.v_compaction_size v join public.chats c on c.id = v.chat_id
            where v.cc_version = '2.1.330'),
  'o-5', 'v_compaction_size: the copy kept is the one under the chat that started first');

-- 6. prompts before compact / the 40-prompt rule
select is((select array_agg(row(prompts_counted, prompts_reported, role)::text order by occurred_at)
             from public.v_prompts_before_compact),
  array[row(3, 3, 'orchestrator')::text, row(2, 2, 'orchestrator')::text],
  'v_prompts_before_compact: prompts since chat start, then since the last compact');
select is((select row(prompts_before, prompts_basis, passed_40)::text from public.v_orchestrator_prompt_rule v
             join public.chats c on c.id = v.chat_id where c.cli_session_id = 'o-5'),
  row(3, 'turns', false)::text, 'v_orchestrator_prompt_rule: prompts before the first auto-compact');
select is((select row(prompts_before, prompts_basis, passed_40)::text from public.v_orchestrator_prompt_rule v
             join public.chats c on c.id = v.chat_id where c.cli_session_id = 'b3-5'),
  row(45, 'chat total', true)::text, 'v_orchestrator_prompt_rule: a receipt-only chat with no compaction uses its prompt total');
select is((select distinct row(orchestrators_passed_40, orchestrators_known, share_passed_40)::text from public.v_orchestrator_prompt_rule),
  row(1, 2, 0.50000000000000000000)::text, 'v_orchestrator_prompt_rule: share of orchestrators that passed 40 prompts');

-- 7. model mix (and the SAST week boundary)
select is(date_trunc('week', '2026-12-06T21:30Z'::timestamptz at time zone 'Africa/Johannesburg')::date, '2026-11-30'::date,
  'SAST week: Sunday 23:30 SAST is in the week starting Monday 30 Nov');
select is((select row(chats, cache_write_5m_tokens, round(cost_usd, 4))::text from public.v_model_mix
            where week_sast = '2026-11-30' and model = 'claude-opus-5-5' and role = 'orchestrator'),
  row(2, 2100000, 13.6400)::text, 'v_model_mix: Opus for orchestrators (turns + a receipt)');
select is((select row(chats, output_tokens, round(cost_usd, 4))::text from public.v_model_mix
            where week_sast = '2026-11-30' and model = 'claude-sonnet-5-5' and role = 'builder'),
  row(3, 325000, 3.2500)::text, 'v_model_mix: Sonnet for builders');
select is((select row(output_tokens, round(cost_usd, 4))::text from public.v_model_mix
            where week_sast = '2026-11-30' and model = 'claude-opus-5-5' and role = 'other'),
  row(150000, 3.0000)::text, 'v_model_mix: a turn at Sunday 23:30 SAST lands in that week (with the receipt part)');
select is((select row(output_tokens, round(cost_usd, 4))::text from public.v_model_mix
            where week_sast = '2026-12-07' and model = 'claude-opus-5-5' and role = 'other'),
  row(10000, 0.2000)::text, 'v_model_mix: a turn at Monday 00:30 SAST (Sunday in UTC) lands in the next week');
select is((select round(sum(cost_usd), 4) from public.v_model_mix), 20.0900,
  'v_model_mix: every dollar once (equals v_chat_cost)');
select is((select count(*)::int from public.v_model_mix), 4, 'v_model_mix: four week x model x role rows');

-- An override survives a title change; the parse follows the title.
reset role;
update public.chats set title = 'Store 513 checkout' where cli_session_id = 'x-5';
set local role authenticated;
set local request.jwt.claims to '{"sub":"00000000-0000-4000-8000-0000000005a0","role":"authenticated"}';
select is((select row(parsed_tickets, override_tickets)::text from public.chat_tickets ct
             join public.chats c on c.id = ct.chat_id where c.cli_session_id = 'x-5'),
  row('{513}'::integer[], '{777}'::integer[])::text, 'chat_tickets: a new title is re-parsed and the override kept');

-- Access: another signed-in user sees nothing --------------------------------------
set local request.jwt.claims to '{"sub":"00000000-0000-4000-8000-0000000005b0","role":"authenticated"}';
select is_empty('select 1 from public.v_chat_cost',                'other user: v_chat_cost is empty');
select is_empty('select 1 from public.v_orchestrator_run',         'other user: v_orchestrator_run is empty');
select is_empty('select 1 from public.v_ticket_cost',              'other user: v_ticket_cost is empty');
select is_empty('select 1 from public.v_ticket_chat_cost',         'other user: v_ticket_chat_cost is empty');
select is_empty('select 1 from public.v_cache_rebuild',            'other user: v_cache_rebuild is empty');
select is_empty('select 1 from public.v_cache_rebuild_daily',      'other user: v_cache_rebuild_daily is empty');
select is_empty('select 1 from public.v_compaction_size',          'other user: v_compaction_size is empty');
select is_empty('select 1 from public.v_prompts_before_compact',   'other user: v_prompts_before_compact is empty');
select is_empty('select 1 from public.v_orchestrator_prompt_rule', 'other user: v_orchestrator_prompt_rule is empty');
select is_empty('select 1 from public.v_model_mix',                'other user: v_model_mix is empty');
select is_empty('select 1 from public.chat_tickets',               'other user: chat_tickets is empty');
reset role;

-- Access: anon has no grant on any view, the table or the helpers ---------------------
select is(
  (select array_agg(c.relname::text order by c.relname) from pg_class c join pg_namespace n on n.oid = c.relnamespace
    where n.nspname in ('public', 'private') and c.relkind in ('v', 'r')
      and (c.relname like 'v\_%' or c.relname in ('chat_tickets', 'price_periods', 'chat_roles', 'compactions_once',
                                                   'usage_rows', 'chat_ticket_rows'))
      and has_table_privilege('anon', c.oid, 'select')),
  null, 'anon has SELECT on none of the views, chat_tickets or the helper views');
select is(
  (select array_agg(c.relname::text order by c.relname) from pg_class c join pg_namespace n on n.oid = c.relnamespace
    where n.nspname = 'public' and c.relkind = 'v'
      and not coalesce((select bool_and(o.option_value = 'true') from pg_options_to_table(c.reloptions) o
                         where o.option_name = 'security_invoker'), false)),
  null, 'every public view is security_invoker');
set local role anon;
set local request.jwt.claims to '{"role":"anon"}';
select throws_ok('select * from public.v_chat_cost', '42501', null, 'anon cannot select v_chat_cost');
select throws_ok('select * from public.v_model_mix', '42501', null, 'anon cannot select v_model_mix');
reset role;

select * from finish();
rollback;
