-- what the dashboard reads. Every view it reads gives the owner
-- rows, another signed-in user none, and anon an error; plus 0011's
-- v_chat_cost.repo and v_chat_size_series.
begin;
create extension if not exists pgtap with schema extensions;
select plan(29);

insert into auth.users (id, aud, role, email) values
  ('00000000-0000-4000-8000-0000000006aa', 'authenticated', 'authenticated', 'owner6@test.local'),
  ('00000000-0000-4000-8000-0000000006bb', 'authenticated', 'authenticated', 'other6@test.local');
insert into private.app_owner (user_id) values ('00000000-0000-4000-8000-0000000006aa');

insert into public.sources (id, name, key_hash)
values ('10000000-0000-4000-8000-000000000006', 'test-src-6', repeat('6', 64));

-- An orchestrator (with a repo and a ticket in its title) and one builder.
insert into public.chats (id, cli_session_id, source_id, title, repo, receipt_source, first_seen_at, last_seen_at,
                          last_model, output_tokens, cost_usd, user_turns)
values ('20000000-0000-4000-8000-000000000061', 'db-6-orch', '10000000-0000-4000-8000-000000000006',
        'Orchestrator for #2445', 'you/Claude-Usage-Dashboard', 'hook',
        '2026-12-06T08:00:00Z', '2026-12-06T10:00:00Z', 'claude-opus-5-5', 1000, 4.5, 3);
insert into public.chats (id, cli_session_id, source_id, title, parent_chat_id, receipt_source, first_seen_at, last_seen_at,
                          last_model, output_tokens, cost_usd, user_turns)
values ('20000000-0000-4000-8000-000000000062', 'db-6-build', '10000000-0000-4000-8000-000000000006',
        'Builder', '20000000-0000-4000-8000-000000000061', 'hook',
        '2026-12-06T08:30:00Z', '2026-12-06T09:00:00Z', 'claude-opus-5-5', 500, 1.5, 1);

-- Turns of the orchestrator: two with a size (a prompt and a plain
-- continuation), one subagent turn with a size, one prompt with no size.
insert into public.turns (chat_id, turn_key, turn_index, started_at, ended_at, model, output_tokens, cost_usd,
                          context_tokens, continuation_of)
values
  ('20000000-0000-4000-8000-000000000061', 'p1', 0, '2026-12-06T08:00:00Z', '2026-12-06T08:01:00Z', 'claude-opus-5-5', 600, 2.5, 120000, null),
  ('20000000-0000-4000-8000-000000000061', 'p1-cont', 1, '2026-12-06T08:02:00Z', null, 'claude-opus-5-5', 200, 1.0, 180000, 'p1'),
  ('20000000-0000-4000-8000-000000000061', 'agent-a1@msg_1', 0, '2026-12-06T08:03:00Z', '2026-12-06T08:04:00Z', 'claude-haiku-5-5', 100, 0.5, 9000, 'p1'),
  ('20000000-0000-4000-8000-000000000061', 'p2', 2, '2026-12-06T08:05:00Z', '2026-12-06T08:06:00Z', 'claude-opus-5-5', 100, 0.5, null, null);
insert into public.compactions (chat_id, trigger, occurred_at, pre_tokens, dedupe_key)
values ('20000000-0000-4000-8000-000000000061', 'auto', '2026-12-06T09:30:00Z', 367000, 'c-6');

select has_column('public', 'v_chat_cost', 'repo', 'v_chat_cost has repo');
select is((select attnum::int from pg_attribute where attrelid = 'public.v_chat_cost'::regclass and attname = 'repo'),
          (select max(attnum)::int from pg_attribute where attrelid = 'public.v_chat_cost'::regclass and attnum > 0),
          'repo is appended as the last column');
select is((select c.relkind::text || (c.reloptions @> array['security_invoker=true'])::text
             from pg_class c where c.oid = 'public.v_chat_size_series'::regclass),
          'vtrue', 'v_chat_size_series is a security_invoker view');

-- The owner -----------------------------------------------------------------
set local role authenticated;
set local request.jwt.claims to '{"sub":"00000000-0000-4000-8000-0000000006aa","role":"authenticated"}';
select is((select repo from public.v_chat_cost where chat_id = '20000000-0000-4000-8000-000000000061'),
          'you/Claude-Usage-Dashboard', 'owner: v_chat_cost.repo is the chat''s repo');
select is((select repo from public.v_chat_cost where chat_id = '20000000-0000-4000-8000-000000000062'),
          null, 'owner: a chat with no repo has repo null');
select results_eq(
  $$select context_tokens, at, is_prompt from public.v_chat_size_series
     where chat_id = '20000000-0000-4000-8000-000000000061' order by at$$,
  $$values (120000::bigint, '2026-12-06T08:01:00Z'::timestamptz, true),
           (180000::bigint, '2026-12-06T08:02:00Z'::timestamptz, false)$$,
  'owner: size series has the sized prompt and continuation turns, at ended_at else started_at, without subagent or unsized turns');
select isnt_empty('select 1 from public.v_chat_cost',                'owner reads v_chat_cost');
select isnt_empty('select 1 from public.v_orchestrator_run',         'owner reads v_orchestrator_run');
select isnt_empty('select 1 from public.v_ticket_cost',              'owner reads v_ticket_cost');
select isnt_empty('select 1 from public.v_compaction_size',          'owner reads v_compaction_size');
select isnt_empty('select 1 from public.v_orchestrator_prompt_rule', 'owner reads v_orchestrator_prompt_rule');
select isnt_empty('select 1 from public.v_model_mix',                'owner reads v_model_mix');
select isnt_empty('select 1 from public.v_chat_size_series',         'owner reads v_chat_size_series');
reset role;

-- Another signed-in user: no rows from any of them ---------------------------
set local role authenticated;
set local request.jwt.claims to '{"sub":"00000000-0000-4000-8000-0000000006bb","role":"authenticated"}';
select is_empty('select 1 from public.v_chat_cost',                'other user: v_chat_cost is empty');
select is_empty('select 1 from public.v_orchestrator_run',         'other user: v_orchestrator_run is empty');
select is_empty('select 1 from public.v_ticket_cost',              'other user: v_ticket_cost is empty');
select is_empty('select 1 from public.v_compaction_size',          'other user: v_compaction_size is empty');
select is_empty('select 1 from public.v_orchestrator_prompt_rule', 'other user: v_orchestrator_prompt_rule is empty');
select is_empty('select 1 from public.v_model_mix',                'other user: v_model_mix is empty');
select is_empty('select 1 from public.v_chat_size_series',         'other user: v_chat_size_series is empty');
reset role;

-- anon: every read is refused ------------------------------------------------
set local role anon;
set local request.jwt.claims to '{"role":"anon"}';
select throws_ok('select * from public.v_chat_cost',                '42501', null, 'anon cannot select v_chat_cost');
select throws_ok('select * from public.v_orchestrator_run',         '42501', null, 'anon cannot select v_orchestrator_run');
select throws_ok('select * from public.v_ticket_cost',              '42501', null, 'anon cannot select v_ticket_cost');
select throws_ok('select * from public.v_compaction_size',          '42501', null, 'anon cannot select v_compaction_size');
select throws_ok('select * from public.v_orchestrator_prompt_rule', '42501', null, 'anon cannot select v_orchestrator_prompt_rule');
select throws_ok('select * from public.v_model_mix',                '42501', null, 'anon cannot select v_model_mix');
select throws_ok('select * from public.v_chat_size_series',         '42501', null, 'anon cannot select v_chat_size_series');
reset role;

select ok(not has_table_privilege('anon', 'public.v_chat_size_series', 'select'), 'anon has no SELECT on v_chat_size_series');
select ok(not has_table_privilege('authenticated', 'public.v_chat_size_series', 'insert'), 'authenticated cannot write v_chat_size_series');

select * from finish();
rollback;
