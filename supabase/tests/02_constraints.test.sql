-- unique constraints / dedupe, key hashing, seeded prices.
begin;
create extension if not exists pgtap with schema extensions;
select plan(18);

insert into public.sources (id, name, key_hash)
values ('10000000-0000-4000-8000-000000000001', 'laptop', repeat('a', 64));
insert into public.chats (id, cli_session_id, cloud_session_id, source_id, receipt_source) values
  ('20000000-0000-4000-8000-000000000001', 'cli-1', 'session_1', '10000000-0000-4000-8000-000000000001', 'hook'),
  ('20000000-0000-4000-8000-000000000002', 'cli-2', null,        '10000000-0000-4000-8000-000000000001', 'backfill');
insert into public.turns (chat_id, turn_key, turn_index)
values ('20000000-0000-4000-8000-000000000001', 'prompt-1', 0);
insert into public.compactions (chat_id, trigger, occurred_at, dedupe_key)
values ('20000000-0000-4000-8000-000000000001', 'auto', now(), 'c-1');
insert into public.transcript_chunks (chat_id, start_offset, end_offset, sha256, object_path)
values ('20000000-0000-4000-8000-000000000001', 0, 100, repeat('b', 64), 'cli-1/0.jsonl');
insert into public.ingest_events (source_id, kind, idempotency_key, payload)
values ('10000000-0000-4000-8000-000000000001', 'turn', 'idem-1', '{}');

-- dedupe -----------------------------------------------------------------
select throws_ok(
  $$insert into public.ingest_events (source_id, kind, idempotency_key, payload)
    values ('10000000-0000-4000-8000-000000000001', 'turn', 'idem-1', '{"again":true}')$$,
  '23505', null, 'duplicate idempotency_key is rejected');
select lives_ok(
  $$insert into public.ingest_events (source_id, kind, idempotency_key, payload)
    values ('10000000-0000-4000-8000-000000000001', 'turn', 'idem-1', '{"again":true}')
    on conflict (idempotency_key) do nothing$$,
  'duplicate idempotency_key with ON CONFLICT DO NOTHING is accepted');
select is((select count(*)::int from public.ingest_events where idempotency_key = 'idem-1'), 1,
  '... and is a no-op');
select throws_ok(
  $$insert into public.turns (chat_id, turn_key, turn_index)
    values ('20000000-0000-4000-8000-000000000001', 'prompt-1', 1)$$,
  '23505', null, 'duplicate turn_key in the same chat is rejected');
select lives_ok(
  $$insert into public.turns (chat_id, turn_key, turn_index)
    values ('20000000-0000-4000-8000-000000000002', 'prompt-1', 0)$$,
  'same turn_key in a different chat is allowed');
select throws_ok(
  $$insert into public.chats (cli_session_id, source_id, receipt_source)
    values ('cli-1', '10000000-0000-4000-8000-000000000001', 'hook')$$,
  '23505', null, 'duplicate cli_session_id is rejected');
select throws_ok(
  $$insert into public.chats (cli_session_id, cloud_session_id, source_id, receipt_source)
    values ('cli-3', 'session_1', '10000000-0000-4000-8000-000000000001', 'hook')$$,
  '23505', null, 'duplicate cloud_session_id is rejected');
select throws_ok(
  $$insert into public.transcript_chunks (chat_id, start_offset, end_offset, sha256, object_path)
    values ('20000000-0000-4000-8000-000000000001', 0, 50, repeat('c', 64), 'cli-1/0b.jsonl')$$,
  '23505', null, 'duplicate (chat_id, start_offset) is rejected');
select throws_ok(
  $$insert into public.compactions (chat_id, trigger, occurred_at, dedupe_key)
    values ('20000000-0000-4000-8000-000000000001', 'manual', now(), 'c-1')$$,
  '23505', null, 'duplicate compaction dedupe key in the same chat is rejected');

-- keys are stored hashed only ------------------------------------------
select throws_ok(
  $$insert into public.sources (name, key_hash) values ('cloud-default', 'sk-raw-ingest-key')$$,
  '23514', null, 'a raw (non-sha256) key is rejected in key_hash');

-- money precision ------------------------------------------------------
update public.turns set cost_usd = 0.0000005
 where chat_id = '20000000-0000-4000-8000-000000000001' and turn_key = 'prompt-1';
select is(
  (select cost_usd from public.turns
    where chat_id = '20000000-0000-4000-8000-000000000001' and turn_key = 'prompt-1'),
  0.0000005::numeric,
  'turn cost keeps sub-microdollar precision (50-token Haiku 5.5 cache read)');
select throws_ok(
  $$update public.turns set cost_usd = -0.01$$,
  '23514', null, 'negative turn cost is rejected');
select throws_ok(
  $$update public.chats set cost_usd = -0.01$$,
  '23514', null, 'negative chat cost is rejected');

-- model prices -------------------------------------------------------------
select ok(exists(select 1 from public.model_prices where model = 'claude-opus-5-5'),   'Opus 5.5 is priced');
select ok(exists(select 1 from public.model_prices where model = 'claude-sonnet-5-5'), 'Sonnet 5.5 is priced');
select ok(exists(select 1 from public.model_prices where model = 'claude-haiku-5-5'),  'Haiku 5.5 is priced');
select is(
  (select count(*)::int from public.model_prices
    where cache_write_5m_usd_per_mtok <> input_usd_per_mtok * 1.25
       or cache_write_1h_usd_per_mtok <> input_usd_per_mtok * 2), 0,
  'cache writes are 1.25x (5m) and 2x (1h) input for every model');
select is(
  (select count(*)::int from public.model_prices where coalesce(source, '') = ''), 0,
  'every price row cites its source');

select * from finish();
rollback;
