-- subagent turns (continuation_of + turn_key 'agent-…', 0010).
begin;
create extension if not exists pgtap with schema extensions;
select plan(8);

insert into public.sources (id, name, key_hash)
values ('10000000-0000-4000-8000-000000000008', 'test-src-8', repeat('8', 64));

-- Prompt 1 (Opus) ends 10:00:05; a subagent request (Haiku) ends 10:09,
-- sent LATER than everything else; prompt 2 starts 10:10 (10 min after the
-- last main turn ended, 1 min after the subagent).
select private.ingest_apply('10000000-0000-4000-8000-000000000008',
  '{"v":1,"kind":"turn","idempotency_key":"t8-main-1","sent_at":"2026-12-01T10:00:06Z","client":{"cc_version":"2.1.340"},
    "data":{"cli_session_id":"db-8","title":"Main chat","cwd":"/main","turn_key":"p1","turn_index":0,
            "started_at":"2026-12-01T10:00:00Z","ended_at":"2026-12-01T10:00:05Z","model":"claude-opus-5-5",
            "requests":[{"model":"claude-opus-5-5","input_tokens":0,"output_tokens":1000000}]}}');
select private.ingest_apply('10000000-0000-4000-8000-000000000008',
  '{"v":1,"kind":"turn","idempotency_key":"t8-main-2","sent_at":"2026-12-01T10:11:00Z","client":{"cc_version":"2.1.340"},
    "data":{"cli_session_id":"db-8","title":"Main chat","turn_key":"p2","turn_index":1,
            "started_at":"2026-12-01T10:10:00Z","ended_at":"2026-12-01T10:10:30Z","model":"claude-opus-5-5",
            "requests":[{"model":"claude-opus-5-5","input_tokens":0,"output_tokens":0}]}}');
select private.ingest_apply('10000000-0000-4000-8000-000000000008',
  '{"v":1,"kind":"turn","idempotency_key":"t8-sub-1","sent_at":"2026-12-01T12:00:00Z","client":{"cc_version":"9.9.999"},
    "data":{"cli_session_id":"db-8","title":"Other title","cwd":"/elsewhere","turn_key":"agent-a1@msg_1",
            "turn_index":0,"continuation_of":"p1","started_at":"2026-12-01T10:08:00Z","ended_at":"2026-12-01T10:09:00Z",
            "model":"claude-haiku-5-5",
            "requests":[{"model":"claude-haiku-5-5","input_tokens":0,"output_tokens":1000000}]}}');

select is((select row(c.last_model, c.title, c.cwd, c.last_cc_version, c.meta_sent_at)::text
             from public.chats c where c.cli_session_id = 'db-8'),
  row('claude-opus-5-5', 'Main chat', '/main', '2.1.340', '2026-12-01T10:11:00Z'::timestamptz)::text,
  'a newer subagent turn does not move chat metadata');
select is((select t.model from public.turns t join public.chats c on c.id = t.chat_id
            where c.cli_session_id = 'db-8' and t.turn_key = 'agent-a1@msg_1'),
  'claude-haiku-5-5', 'the subagent turn keeps its own model');
-- Opus 5.5 output $20/MTok, Haiku 5.5 output $0.50/MTok.
select is((select row(c.user_turns, c.output_tokens, c.cost_usd)::text from public.chats c where c.cli_session_id = 'db-8'),
  row(2, 2000000::bigint, 20.5::numeric(18,10))::text,
  'subagent tokens and cost count, not as a user turn');

select is((select v.turns_stored from public.v_chat_cost v where v.cli_session_id = 'db-8'), 2::bigint,
  'turns_stored counts main-chat turns only');
select is((select v.cost_usd from public.v_chat_cost v where v.cli_session_id = 'db-8'), 20.5::numeric(18,10),
  'v_chat_cost keeps the subagent cost');
select is((select u.idle_5m from private.usage_rows u join public.turns t on t.id = u.turn_id
            where t.turn_key = 'p2'),
  true, 'a subagent turn ending just before a prompt does not hide its idle gap');
select is((select sum(u.cost_usd) from private.usage_rows u join public.chats c on c.id = u.chat_id
            where c.cli_session_id = 'db-8'), 20.5::numeric,
  'usage rows still sum to the chat cost');

-- A chat first seen through a subagent turn takes its metadata from the
-- next main turn, even one sent earlier.
select private.ingest_apply('10000000-0000-4000-8000-000000000008',
  '{"v":1,"kind":"turn","idempotency_key":"t8b-sub","sent_at":"2026-12-02T12:00:00Z","client":{},
    "data":{"cli_session_id":"db-8b","turn_key":"agent-a2@msg_2","turn_index":0,"continuation_of":"start",
            "ended_at":"2026-12-02T09:00:00Z","model":"claude-haiku-5-5","requests":[{"model":"claude-haiku-5-5"}]}}');
select private.ingest_apply('10000000-0000-4000-8000-000000000008',
  '{"v":1,"kind":"turn","idempotency_key":"t8b-main","sent_at":"2026-12-02T10:00:00Z","client":{},
    "data":{"cli_session_id":"db-8b","title":"B","turn_key":"pb","turn_index":0,"ended_at":"2026-12-02T09:30:00Z",
            "model":"claude-opus-5-5","requests":[{"model":"claude-opus-5-5"}]}}');
select is((select row(c.title, c.last_model)::text from public.chats c where c.cli_session_id = 'db-8b'),
  row('B', 'claude-opus-5-5')::text, 'a chat created by a subagent turn gets its metadata from the main turn');

select * from finish();
rollback;
