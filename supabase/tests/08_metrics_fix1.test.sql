-- 
--   R1  orchestrator: $4.50 list receipt with 45 prompts, then 1 hook turn,
--       no compaction (chats.user_turns = 46); child R1C.
--   R2  orchestrator: receipt with 45 prompts as of 10:00Z, prompt turns at
--       10:10 and 10:20, auto-compact 10:30, turn 10:40, auto-compact 11:00;
--       child R2C.
--   Z   an Opus hook turn ($1.00 computed, Mon 30 Nov) later covered by a
--       $0.50 list receipt as of Mon 7 Dec.
--   H   Haiku 5.5: one turn whose only request is over 100K (long tier), one
--       turn with one long and one short request (mixed).
--   E   Sonnet turns with gaps of exactly 5 and exactly 60 minutes, starting
--       Sun 6 Dec 23:30 SAST, and an auto-compact at Mon 7 Dec 00:40 SAST.
--   C1/C2 parent links that form a cycle.
--   R3  orchestrator (fix round 2): receipt with 45 prompts as of 10:00, an
--       auto-compact at 09:00, a hook turn at 11:00, an auto-compact at 12:00.
--   R4  hook turns at 09:00 and 09:10, auto-compact 09:20, session_end with
--       2 prompts as of 09:30, a turn at 10:00, auto-compact 10:30.
begin;
create extension if not exists pgtap with schema extensions;
select plan(38);

insert into auth.users (id, aud, role, email) values
  ('00000000-0000-4000-8000-0000000008a0', 'authenticated', 'authenticated', 'owner8@test.local');
insert into private.app_owner (user_id) values ('00000000-0000-4000-8000-0000000008a0');
insert into public.sources (id, name, key_hash)
values ('10000000-0000-4000-8000-000000000008', 'laptop', repeat('8', 64));

create function pg_temp.send(p_kind text, p_key text, p_sent text, p_data jsonb) returns jsonb
language sql as $$
  select private.ingest_apply('10000000-0000-4000-8000-000000000008', jsonb_build_object(
    'v', 1, 'kind', p_kind, 'idempotency_key', p_key, 'sent_at', p_sent, 'client', '{"cc_version":"2.1.350"}'::jsonb,
    'data', p_data));
$$;
create function pg_temp.receipt(p_cli text, p_cloud text, p_parent text, p_first text, p_last text,
                                p_model text, p_turns int, p_output bigint, p_cost numeric) returns jsonb
language sql as $$
  select pg_temp.send('receipt', 'receipt:' || p_cli, '2026-12-07T12:00:00Z', jsonb_strip_nulls(jsonb_build_object(
    'cli_session_id', p_cli, 'cloud_session_id', p_cloud, 'parent_cloud_session_id', p_parent,
    'title', 'chat ' || p_cli, 'first_seen_at', p_first, 'last_seen_at', p_last, 'last_model', p_model,
    'totals', jsonb_build_object('input_tokens', 0, 'output_tokens', p_output, 'cache_read_tokens', 0,
                                 'cache_write_5m_tokens', 0, 'cache_write_1h_tokens', 0, 'user_turns', p_turns,
                                 'cost_usd', p_cost, 'cost_basis', 'list'))));
$$;
create function pg_temp.turn(p_cli text, p_key text, p_idx int, p_start text, p_end text, p_requests jsonb) returns jsonb
language sql as $$
  select pg_temp.send('turn', 'turn:' || p_cli || ':' || p_key, p_end, jsonb_build_object(
    'cli_session_id', p_cli, 'turn_key', p_key, 'turn_index', p_idx, 'started_at', p_start, 'ended_at', p_end,
    'requests', p_requests));
$$;
create function pg_temp.compact(p_cli text, p_uuid text, p_at text) returns jsonb
language sql as $$
  select pg_temp.send('compact', 'compact:' || p_cli || ':' || p_uuid, p_at, jsonb_build_object(
    'cli_session_id', p_cli, 'trigger', 'auto', 'occurred_at', p_at, 'dedupe_key', p_uuid,
    'pre_tokens', 150000, 'context_window', 200000, 'model', 'claude-opus-5-5'));
$$;

-- R1 / R1C
select pg_temp.receipt('r1', 'session_r1', null, '2026-11-10T08:00:00Z', '2026-11-10T09:00:00Z', 'claude-opus-5-5', 45, 0, 4.5);
select pg_temp.turn('r1', 'r1-t1', 45, '2026-11-10T09:30:00Z', '2026-11-10T09:31:00Z',
                    '[{"model":"claude-opus-5-5","output_tokens":1000}]');
select pg_temp.receipt('r1c', 'session_r1c', 'session_r1', '2026-11-10T08:30:00Z', '2026-11-10T09:20:00Z', 'claude-sonnet-5-5', 3, 0, 0.3);
-- R2 / R2C
select pg_temp.receipt('r2', 'session_r2', null, '2026-11-11T08:00:00Z', '2026-11-11T10:00:00Z', 'claude-opus-5-5', 45, 0, 4.5);
select pg_temp.turn('r2', 'r2-t1', 45, '2026-11-11T10:10:00Z', '2026-11-11T10:11:00Z', '[{"model":"claude-opus-5-5","output_tokens":100}]');
select pg_temp.turn('r2', 'r2-t2', 46, '2026-11-11T10:20:00Z', '2026-11-11T10:21:00Z', '[{"model":"claude-opus-5-5","output_tokens":100}]');
select pg_temp.compact('r2', 'bbbbbbbb-0000-4000-8000-000000000001', '2026-11-11T10:30:00Z');
select pg_temp.turn('r2', 'r2-t3', 47, '2026-11-11T10:40:00Z', '2026-11-11T10:41:00Z', '[{"model":"claude-opus-5-5","output_tokens":100}]');
select pg_temp.compact('r2', 'bbbbbbbb-0000-4000-8000-000000000002', '2026-11-11T11:00:00Z');
select pg_temp.receipt('r2c', 'session_r2c', 'session_r2', '2026-11-11T09:00:00Z', '2026-11-11T09:30:00Z', 'claude-sonnet-5-5', 2, 0, 0.2);
-- Z: turn first, then a receipt that covers it
select pg_temp.turn('z', 'z-t1', 0, '2026-11-30T10:00:00Z', '2026-11-30T10:01:00Z', '[{"model":"claude-opus-5-5","output_tokens":50000}]');
select pg_temp.receipt('z', null, null, '2026-11-30T10:00:00Z', '2026-12-07T10:00:00Z', 'claude-opus-5-5', 1, 50000, 0.5);
-- H: Haiku 5.5 long tier
select pg_temp.turn('h', 'h-t1', 0, '2026-11-20T10:00:00Z', '2026-11-20T10:01:00Z',
                    '[{"model":"claude-haiku-5-5","cache_write_5m_tokens":150000}]');
select pg_temp.turn('h', 'h-t2', 1, '2026-11-20T10:02:00Z', '2026-11-20T10:03:00Z',
                    '[{"model":"claude-haiku-5-5","cache_write_5m_tokens":150000},{"model":"claude-haiku-5-5","cache_write_5m_tokens":1000}]');
-- E: exactly 5 and exactly 60 minutes, across the SAST week boundary
select pg_temp.turn('e', 'e-t1', 0, '2026-12-06T21:30:00Z', '2026-12-06T21:31:00Z', '[{"model":"claude-sonnet-5-5","cache_write_5m_tokens":500}]');
select pg_temp.turn('e', 'e-t2', 1, '2026-12-06T21:36:00Z', '2026-12-06T21:37:00Z', '[{"model":"claude-sonnet-5-5","cache_write_5m_tokens":1000}]');
select pg_temp.turn('e', 'e-t3', 2, '2026-12-06T22:37:00Z', '2026-12-06T22:38:00Z',
                    '[{"model":"claude-sonnet-5-5","cache_write_5m_tokens":2000,"cache_write_1h_tokens":3000}]');
select pg_temp.compact('e', 'eeeeeeee-0000-4000-8000-000000000001', '2026-12-06T22:40:00Z');
-- R3 / R3C: compactions before and after the receipt's "as of"
select pg_temp.receipt('r3', 'session_r3', null, '2026-11-12T08:00:00Z', '2026-11-12T10:00:00Z', 'claude-opus-5-5', 45, 0, 4.5);
select pg_temp.compact('r3', 'cccccccc-0000-4000-8000-000000000001', '2026-11-12T09:00:00Z');
select pg_temp.turn('r3', 'r3-t1', 45, '2026-11-12T11:00:00Z', '2026-11-12T11:01:00Z', '[{"model":"claude-opus-5-5","output_tokens":100}]');
select pg_temp.compact('r3', 'cccccccc-0000-4000-8000-000000000002', '2026-11-12T12:00:00Z');
select pg_temp.receipt('r3c', 'session_r3c', 'session_r3', '2026-11-12T08:30:00Z', '2026-11-12T09:30:00Z', 'claude-sonnet-5-5', 1, 0, 0.1);
-- R4: the hook saw everything the session_end covers
select pg_temp.turn('r4', 'r4-t1', 0, '2026-11-13T09:00:00Z', '2026-11-13T09:01:00Z', '[{"model":"claude-opus-5-5","output_tokens":100}]');
select pg_temp.turn('r4', 'r4-t2', 1, '2026-11-13T09:10:00Z', '2026-11-13T09:11:00Z', '[{"model":"claude-opus-5-5","output_tokens":100}]');
select pg_temp.compact('r4', 'dddddddd-0000-4000-8000-000000000001', '2026-11-13T09:20:00Z');
select pg_temp.send('session_end', 'session_end:r4', '2026-11-13T09:30:00Z', jsonb_build_object(
  'cli_session_id', 'r4', 'ended_at', '2026-11-13T09:30:00Z', 'end_reason', 'other',
  'totals', jsonb_build_object('input_tokens', 0, 'output_tokens', 200, 'cache_read_tokens', 0,
                               'cache_write_5m_tokens', 0, 'cache_write_1h_tokens', 0, 'user_turns', 2)));
select pg_temp.turn('r4', 'r4-t3', 2, '2026-11-13T10:00:00Z', '2026-11-13T10:01:00Z', '[{"model":"claude-opus-5-5","output_tokens":100}]');
select pg_temp.compact('r4', 'dddddddd-0000-4000-8000-000000000002', '2026-11-13T10:30:00Z');
-- C1 <-> C2 cycle
insert into public.chats (id, cli_session_id, source_id, receipt_source, first_seen_at, last_seen_at)
values ('80000000-0000-4000-8000-0000000000c1', 'c1', '10000000-0000-4000-8000-000000000008', 'hook', '2026-11-01T00:00Z', '2026-11-01T01:00Z'),
       ('80000000-0000-4000-8000-0000000000c2', 'c2', '10000000-0000-4000-8000-000000000008', 'hook', '2026-11-01T00:10Z', '2026-11-01T00:20Z');
update public.chats set parent_chat_id = '80000000-0000-4000-8000-0000000000c1' where cli_session_id = 'c2';
update public.chats set parent_chat_id = '80000000-0000-4000-8000-0000000000c2' where cli_session_id = 'c1';

-- Ticket parse (as postgres)
select is(private.parse_ticket_numbers('#2031 may need retry'), '{2031}'::integer[], 'parse: a # ticket next to "may" is kept');
select is(private.parse_ticket_numbers('Fix 2045 May be flaky'), '{2045}'::integer[], 'parse: 20xx before the word "May" is a ticket');
select is(private.parse_ticket_numbers('this may 2045 break'), '{2045}'::integer[], 'parse: lower-case "may" is not a month');
select is(private.parse_ticket_numbers('#2026 Dec retro'), '{2026}'::integer[], 'parse: # wins over the year rule');
select is(private.parse_ticket_numbers('2445/2513'), '{2445,2513}'::integer[], 'parse: two numbers joined by /');
select is(private.parse_ticket_numbers('ticket 2274/2275'), '{2274,2275}'::integer[], 'parse: "ticket 2274/2275"');
select is(private.parse_ticket_numbers('May 2026 cleanup 512, March 2026 plan 3141'), '{512,3141}'::integer[],
  'parse: a capitalised month + year is a date');
select is(private.parse_ticket_numbers('2026 Dec 6 hotfix 777'), '{777}'::integer[], 'parse: year + month + day is a date');
select is(private.parse_ticket_numbers('2026 roadmap 2445'), '{2026,2445}'::integer[],
  'parse: a bare year not next to a month is a ticket (fix with an override)');
select is(private.parse_ticket_numbers('src/1234 path'), '{}'::integer[], 'parse: a number after a path / is not a ticket');
select is(private.parse_ticket_numbers('2445-2513 and 2600-2601-2602'), '{2445,2513,2600,2601,2602}'::integer[],
  'parse: numbers joined by an ASCII hyphen, chains included');
select is(private.parse_ticket_numbers('2026-12-06 release 2.1.340-2445, 12-345'), '{}'::integer[],
  'parse: ISO dates, version parts and short numbers around a hyphen are still ignored');

set local role authenticated;
set local request.jwt.claims to '{"sub":"00000000-0000-4000-8000-0000000008a0","role":"authenticated"}';

-- 1. prompts with a receipt baseline
select is((select user_turns from public.v_chat_cost where cli_session_id = 'r1'), 46, 'R1: user_turns = 45 (receipt) + 1 turn');
select is((select row(prompts_before, prompts_basis, passed_40)::text from public.v_orchestrator_prompt_rule v
             join public.chats c on c.id = v.chat_id where c.cli_session_id = 'r1'),
  row(46, 'chat total', true)::text, 'v_orchestrator_prompt_rule: no compaction, receipt + turn = 46 prompts');
select is((select array_agg(row(prompts_counted, prompts_basis)::text order by occurred_at)
             from public.v_prompts_before_compact v join public.chats c on c.id = v.chat_id where c.cli_session_id = 'r2'),
  array[row(47, 'baseline + turns')::text, row(1, 'baseline + turns')::text],
  'v_prompts_before_compact: 45 (receipt) + 2 turns before the first compact, then 1');
select is((select row(prompts_before, prompts_basis, passed_40)::text from public.v_orchestrator_prompt_rule v
             join public.chats c on c.id = v.chat_id where c.cli_session_id = 'r2'),
  row(47, 'baseline + turns', true)::text, 'v_orchestrator_prompt_rule: receipt prompts + turns before the first auto-compact');
select is((select row(prompts_before, prompts_basis, passed_40)::text from public.v_orchestrator_prompt_rule v
             join public.chats c on c.id = v.chat_id where c.cli_session_id = 'r3'),
  row(null::bigint, 'unknown', null::boolean)::text,
  'v_orchestrator_prompt_rule: an auto-compact before the receipt''s "as of" is unknown (the hook didn''t see those 45 prompts)');
select is((select array_agg(row(prompts_counted, prompts_basis)::text order by occurred_at)
             from public.v_prompts_before_compact v join public.chats c on c.id = v.chat_id where c.cli_session_id = 'r3'),
  array[row(null::bigint, 'unknown')::text, row(null::bigint, 'unknown')::text],
  'v_prompts_before_compact: before "as of" is unknown, and so is the count since that compaction');
select is((select array_agg(row(prompts_counted, prompts_basis)::text order by occurred_at)
             from public.v_prompts_before_compact v join public.chats c on c.id = v.chat_id where c.cli_session_id = 'r4'),
  array[row(2, 'turns')::text, row(1, 'baseline + turns')::text],
  'v_prompts_before_compact: before "as of" counts turns when they add up to the baseline''s prompts');
select is((select user_turns from public.v_chat_cost where cli_session_id = 'r4'), 3, 'R4: user_turns = 2 (session_end) + 1');
select is((select distinct row(orchestrators_passed_40, orchestrators_known, share_passed_40)::text from public.v_orchestrator_prompt_rule),
  row(2, 4, 0.50000000000000000000)::text, 'v_orchestrator_prompt_rule: share over R1, R2 and the cycle chats; R3 (unknown) left out');
select is((select count(*)::int from public.v_orchestrator_prompt_rule), 5, 'v_orchestrator_prompt_rule: R3 still has a row');

-- 3. a receipt that covers a hook turn
select is((select row(round(cost_usd, 4), cost_basis, output_tokens)::text from public.v_chat_cost where cli_session_id = 'z'),
  row(0.5000, 'list', 50000)::text, 'Z: the receipt replaces the turn it covers');
select is((select array_agg(row(date_trunc('week', u.at at time zone 'Africa/Johannesburg')::date, u.model,
                                u.output_tokens, round(u.cost_usd, 4))::text order by u.at)
             from private.usage_rows u join public.chats c on c.id = u.chat_id
            where c.cli_session_id = 'z'),
  array[row('2026-11-30'::date, 'claude-opus-5-5', 50000, 1.0000)::text,
        row('2026-12-07'::date, '(baseline adjustment)', 0, -0.5000)::text],
  'Z: the turn stays in its week; the receipt''s correction is its own row at the receipt''s time');
select is((select row(output_tokens, round(cost_usd, 4))::text from public.v_model_mix
            where week_sast = '2026-12-07' and model = '(baseline adjustment)'),
  row(0, -0.5000)::text, 'v_model_mix: the baseline adjustment is labelled, not filed under a model');
select is((select round(sum(cost_usd), 6) from public.v_model_mix), (select round(sum(cost_usd), 6) from public.v_chat_cost),
  'v_model_mix still sums to v_chat_cost');
select is((select array_agg(distinct row_kind order by row_kind) from private.usage_rows u join public.chats c on c.id = u.chat_id
            where c.cli_session_id in ('r1', 'z')),
  '{baseline_adjustment,chat_remainder,turn}'::text[],
  'a receipt with no covered turn is a chat remainder; one that covers a turn is an adjustment');

-- 4. Haiku 5.5 long-prompt tier in cache costs
select is((select row(v.cache_write_5m_tokens, round(v.cache_write_5m_cost_usd, 6), long_prompt_turns, mixed_price_turns, unpriced_turns)::text
             from public.v_cache_rebuild v join public.chats c on c.id = v.chat_id where c.cli_session_id = 'h'),
  row(301000, 0.112625, 1, 1, 0)::text,
  'v_cache_rebuild: an all-long turn at the >100K tier ($0.09375), a mixed turn at the standard rate and flagged');
select is((select round(sum(t.cost_usd), 6) from public.turns t join public.chats c on c.id = t.chat_id
            where c.cli_session_id = 'h' and t.turn_key = 'h-t1'),
  0.093750, 'the receiver priced the long turn at $0.09375 (the view agrees)');

-- Idle gaps of exactly 5 and 60 minutes
select is((select row(v.idle_5m_turns, v.idle_5m_tokens, v.idle_1h_turns, v.idle_1h_tokens)::text
             from public.v_cache_rebuild v join public.chats c on c.id = v.chat_id where c.cli_session_id = 'e'),
  row(1, 2000, 0, 0)::text, 'idle: exactly 5 min is not idle, exactly 60 min is idle for 5m only');

-- SAST week boundary on the other views
select is((select week_sast from public.v_chat_cost where cli_session_id = 'e'), '2026-11-30'::date,
  'v_chat_cost: a chat started Sunday 23:31 SAST is in that week');
select is((select v.week_sast from public.v_compaction_size v join public.chats c on c.id = v.chat_id where c.cli_session_id = 'e'),
  '2026-12-07'::date, 'v_compaction_size: Monday 00:40 SAST (Sunday UTC) is the next week');
select is((select v.week_sast from public.v_prompts_before_compact v join public.chats c on c.id = v.chat_id where c.cli_session_id = 'e'),
  '2026-12-07'::date, 'v_prompts_before_compact: same week rule');
select is((select array_agg(day_sast order by day_sast) from public.v_cache_rebuild_daily where day_sast in ('2026-12-06', '2026-12-07')),
  '{2026-12-06,2026-12-07}'::date[], 'v_cache_rebuild_daily: E''s turns split over Sunday and Monday SAST');
select is((select cache_write_5m_tokens from public.v_cache_rebuild_daily where day_sast = '2026-12-07'), 2000::numeric,
  'v_cache_rebuild_daily: the 00:37 SAST turn is on Monday');

-- Cycle in parent links
select is((select row(builders, descendants)::text from public.v_orchestrator_run where cli_session_id = 'c1'),
  row(1, 1)::text, 'v_orchestrator_run: a parent cycle terminates (C1 -> C2, not back to C1)');
select is((select count(*)::int from public.v_orchestrator_run where cli_session_id in ('c1', 'c2')), 2,
  'v_orchestrator_run: both chats in the cycle get a row');

-- Nested child links from receipts
select is((select row(builders, round(total_cost_usd, 4))::text from public.v_orchestrator_run where cli_session_id = 'r2'),
  row(1, 4.7060)::text, 'v_orchestrator_run: receipt parent links (R2 $4.50 + 3 turns $0.006 + R2C $0.20)');
reset role;

select * from finish();
rollback;
