-- weekly insights. insights_reports is owner-read-only and
-- service-role-written; sources.kind separates ingest and insights keys;
-- private.insights_week_data gives a week's numbers + the 4 weeks before,
-- with no chat titles, and only the service role may call it.
begin;
create extension if not exists pgtap with schema extensions;
select plan(40);

insert into auth.users (id, aud, role, email) values
  ('00000000-0000-4000-8000-0000000007aa', 'authenticated', 'authenticated', 'owner7@test.local'),
  ('00000000-0000-4000-8000-0000000007bb', 'authenticated', 'authenticated', 'other7@test.local');
insert into private.app_owner (user_id) values ('00000000-0000-4000-8000-0000000007aa');

-- Schema ----------------------------------------------------------------------
select has_table('public', 'insights_reports', 'insights_reports exists');
select col_is_pk('public', 'insights_reports', 'week_start', 'one report per week_start');
select is((select relrowsecurity from pg_class where oid = 'public.insights_reports'::regclass), true, 'RLS is on');
insert into public.sources (id, name, key_hash)
values ('10000000-0000-4000-8000-000000000007', 'test-src-7', repeat('7', 64));
select is((select kind from public.sources where name = 'test-src-7'), 'ingest', 'a source made the old way is an ingest key');
select lives_ok($$insert into public.sources (name, key_hash, kind) values ('test-ins-7', repeat('8', 64), 'insights')$$,
                'an insights key can be stored');
select throws_ok($$insert into public.sources (name, key_hash, kind) values ('test-bad-7', repeat('9', 64), 'admin')$$,
                 '23514', null, 'any other key kind is refused');

-- Constraints -----------------------------------------------------------------
select throws_ok($$insert into public.insights_reports (week_start, summary) values ('2026-12-01', 'x')$$,
                 '23514', null, 'week_start must be a Monday');
select throws_ok($$insert into public.insights_reports (week_start, summary) values ('2026-11-30', '')$$,
                 '23514', null, 'summary cannot be empty');
select throws_ok($$insert into public.insights_reports (week_start, summary, sections) values ('2026-11-30', 'x', '{}')$$,
                 '23514', null, 'sections must be a JSON array');
select throws_ok($$insert into public.insights_reports (week_start, summary, suggestions) values ('2026-11-30', 'x', '"s"')$$,
                 '23514', null, 'suggestions must be a JSON array');
select throws_ok($$insert into public.insights_reports (week_start, summary, cost_covered) values ('2026-11-30', 'x', -1)$$,
                 '23514', null, 'cost_covered cannot be negative');
insert into public.insights_reports (week_start, summary, sections, suggestions, model, chats_covered, cost_covered)
values ('2026-11-30', 'Last week cost $10.', '[{"title":"Cost","body":"Up."}]',
        '[{"skill":"orchestrator","change":"Hand off at 30 prompts.","why":"1 long chat."}]', 'claude-opus-5-5', 1, 10),
       ('2026-11-23', 'The week before.', '[]', '[]', null, 0, 0);
select throws_ok($$insert into public.insights_reports (week_start, summary) values ('2026-11-30', 'again')$$,
                 '23505', null, 'a second row for the same week is refused (the function upserts)');

-- Anon: nothing ---------------------------------------------------------------
set local role anon;
select throws_ok('select * from public.insights_reports', '42501', null, 'anon cannot select reports');
select throws_ok($$insert into public.insights_reports (week_start, summary) values ('2026-11-16', 'x')$$,
                 '42501', null, 'anon cannot insert reports');
select throws_ok($$select private.insights_week_data('2026-11-30')$$, '42501', null, 'anon cannot call insights_week_data');
reset role;

-- Another signed-in user: no rows, no writes ----------------------------------
set local role authenticated;
set local request.jwt.claims to '{"sub":"00000000-0000-4000-8000-0000000007bb","role":"authenticated"}';
select is_empty('select 1 from public.insights_reports', 'other user sees no reports');
reset role;

-- The owner: reads, never writes ------------------------------------------------
set local role authenticated;
set local request.jwt.claims to '{"sub":"00000000-0000-4000-8000-0000000007aa","role":"authenticated"}';
select results_eq('select week_start from public.insights_reports order by week_start desc',
                  $$values ('2026-11-30'::date), ('2026-11-23'::date)$$, 'owner reads every report');
select is((select suggestions->0->>'skill' from public.insights_reports where week_start = '2026-11-30'),
          'orchestrator', 'owner reads the suggestions');
select throws_ok($$insert into public.insights_reports (week_start, summary) values ('2026-11-16', 'x')$$,
                 '42501', null, 'owner cannot insert reports');
select throws_ok($$update public.insights_reports set summary = 'y'$$, '42501', null, 'owner cannot update reports');
select throws_ok($$delete from public.insights_reports$$, '42501', null, 'owner cannot delete reports');
select throws_ok($$select private.insights_week_data('2026-11-30')$$, '42501', null, 'owner cannot call insights_week_data directly');
reset role;

-- insights_week_data ------------------------------------------------------------
-- Week of Mon 30 Nov 2026 (SAST): one chat on Tue 1 Dec with 45 prompts, a
-- repo and ticket 2445 in its secret title; two prompt turns (the second
-- after a 29-minute gap: an idle 5-minute rebuild), one subagent turn, one
-- auto-compact. Its total is $10: $6 in turns, $4 as the chat remainder.
-- The week before: a chat that started Sunday 29 Nov 23:30 SAST ($5, no turns).
insert into public.chats (id, cli_session_id, source_id, title, repo, receipt_source, first_seen_at, last_seen_at,
                          last_model, cost_usd, user_turns)
values ('20000000-0000-4000-8000-000000000071', 'db-7-a', '10000000-0000-4000-8000-000000000007',
        'SECRET-TITLE-7 for #2445', 'you/claude-usage-dashboard', 'hook',
        '2026-12-01T08:00:00Z', '2026-12-01T09:00:00Z', 'claude-opus-5-5', 10, 45),
       ('20000000-0000-4000-8000-000000000072', 'db-7-b', '10000000-0000-4000-8000-000000000007',
        'Late Sunday', null, 'hook',
        '2026-11-29T21:30:00Z', '2026-11-29T21:40:00Z', 'claude-opus-5-5', 5, 2);
insert into public.turns (chat_id, turn_key, turn_index, started_at, ended_at, model, cost_usd, cache_write_5m_tokens,
                          context_tokens, continuation_of)
values
  ('20000000-0000-4000-8000-000000000071', 'p1', 0, '2026-12-01T08:00:00Z', '2026-12-01T08:01:00Z', 'claude-opus-5-5', 3, 1000, 100000, null),
  ('20000000-0000-4000-8000-000000000071', 'p2', 1, '2026-12-01T08:30:00Z', '2026-12-01T08:31:00Z', 'claude-opus-5-5', 2, 2000, 150000, null),
  ('20000000-0000-4000-8000-000000000071', 'agent-a1@msg_1', 0, '2026-12-01T08:30:30Z', '2026-12-01T08:30:50Z', 'claude-haiku-5-5', 1, 0, 9000, 'p2');
insert into public.compactions (chat_id, trigger, occurred_at, pre_tokens, dedupe_key)
values ('20000000-0000-4000-8000-000000000071', 'auto', '2026-12-01T08:45:00Z', 300000, 'c-7');

create temp table j as select private.insights_week_data('2026-11-30') as d;
select is(jsonb_array_length((select d->'weeks' from j)), 5, 'five weeks: the asked week and the 4 before');
select results_eq($$select (e->>'week_start')::date from j, jsonb_array_elements(d->'weeks') e$$,
                  $$values ('2026-11-30'::date), ('2026-11-23'::date), ('2026-11-16'::date), ('2026-11-09'::date), ('2026-11-02'::date)$$,
                  'weeks are newest first, Monday to Monday');
select is((select (d->'weeks'->0->>'cost_usd')::numeric from j), 10.0, 'week cost: turns + chat remainder');
select is((select (d->'weeks'->1->>'cost_usd')::numeric from j), 5.0, 'Sunday 23:30 SAST belongs to the week before');
select is((select (d->'weeks'->2->>'cost_usd')::numeric from j), 0.0, 'an empty week is 0, not missing');
select is((select (d->'weeks'->0->'chats_started'->>'count')::int from j), 1, 'chats started');
select is((select (d->'weeks'->0->'chats_started'->>'prompts')::int from j), 45, 'prompts in chats started');
select is((select (d->'weeks'->0->'chats_started'->>'long_chats_over_40_prompts')::int from j), 1, 'long chats (over 40 prompts)');
select is((select (d->'weeks'->0->'chats_started'->>'size_at_end_max')::int from j), 150000,
          'chat size at end leaves the subagent turn out');
select is((select (d->'weeks'->0->>'prompt_turns')::int from j), 2, 'prompt turns (no subagent or remainder rows)');
select is((select (d->'weeks'->0->'cache'->>'idle_5m_turns')::int from j), 1, 'one idle 5-minute cache rebuild');
select is((select (d->'weeks'->0->'subagents'->>'turns')::int from j), 1, 'subagent turns');
select is((select (d->'weeks'->0->'subagents'->>'cost_usd')::numeric from j), 1.0, 'subagent cost');
select is((select (d->'weeks'->0->'auto_compacts'->>'size_before_max')::int from j), 300000, 'auto-compact size');
select is((select d->'top_repos' from j),
          '[{"repo": "you/claude-usage-dashboard", "chats": 1, "cost_usd": 10.0000}]'::jsonb, 'top repos of the week');
select is((select d->'top_tickets'->0->>'ticket_number' from j), '2445', 'top tickets of the week');
select ok((select d::text from j) not like '%SECRET-TITLE-7%' and (select d::text from j) not like '%Late Sunday%',
          'no chat titles in the output');
select is(private.insights_week_data('2026-12-01'), null, 'a week that does not start on Monday gives null');

select * from finish();
rollback;
