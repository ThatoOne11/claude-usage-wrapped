-- pricing, the long-prompt tier and the ingest functions at the
-- DB level (the HTTP behaviour is tested in supabase/functions/tests/).
begin;
create extension if not exists pgtap with schema extensions;
select plan(16);

-- Model id normalisation ------------------------------------------------
select is(private.normalize_model('claude-opus-5-5[1m]'), 'claude-opus-5-5', '[1m] suffix is removed');
select is(private.normalize_model(' Claude-Haiku-4-5-20251001 '), 'claude-haiku-4-5', 'date suffix and case are normalised');
select is(private.normalize_model(''), null, 'empty model is null');

-- Pricing -----------------------------------------------------------------
select is((select cost from private.price_request('claude-opus-5-5', '2026-12-06', 1000000, 0, 0, 0, 0)), 4.0::numeric,
  'Opus 5.5 input is $4 / MTok');
select is((select row(cost::numeric(18,10), tier)::text from private.price_request('claude-haiku-5-5', '2026-12-06', 100000, 1000000, 0, 0, 0)),
  row(0.51::numeric(18,10), 'standard')::text, 'Haiku 5.5 at exactly 100K prompt tokens is the standard tier');
select is((select row(cost, tier)::text from private.price_request('claude-haiku-5-5', '2026-12-06', 100001, 1000000, 0, 0, 0)),
  row((100001 * 0.5 + 1000000 * 2.5) / 1000000.0, 'long_prompt')::text, 'Haiku 5.5 over 100K prompt tokens is the long-prompt tier');
select is((select tier from private.price_request('claude-haiku-5-5', '2026-12-06', 0, 10, 60000, 0, 50000)), 'long_prompt',
  'cache reads and writes count towards the prompt size');
select is((select cost from private.price_request('claude-haiku-5-5', '2026-12-06', 0, 0, 50000, 0, 0)), 0.0005::numeric,
  'Haiku 5.5 cache read below the tier is $0.01 / MTok');
select is((select row(cost, tier)::text from private.price_request('claude-unknown', '2026-12-06', 10, 10, 0, 0, 0)),
  row(0::numeric, 'unpriced')::text, 'an unknown model costs 0 and is marked unpriced');
select is((select cost from private.price_request('claude-opus-5-5', '2020-01-01', 1000000, 0, 0, 0, 0)), 4.0::numeric,
  'a turn older than every price row uses the earliest row');

-- ingest_apply --------------------------------------------------------------
insert into public.sources (id, name, key_hash)
values ('10000000-0000-4000-8000-000000000002', 'test-src', repeat('c', 64));

select is(private.ingest_apply('10000000-0000-4000-8000-000000000002',
  '{"v":1,"kind":"turn","idempotency_key":"t-1-xxxxxx","sent_at":"2026-12-06T10:00:00Z","client":{},
    "data":{"cli_session_id":"db-cli-1","turn_key":"k1","turn_index":0,
            "requests":[{"model":"claude-haiku-5-5","input_tokens":200000,"output_tokens":0}]}}')->>'status',
  'processed', 'a turn for an unknown chat is processed');
select is((select row(c.source_id, c.user_turns, c.cost_usd)::text from public.chats c where c.cli_session_id = 'db-cli-1'),
  row('10000000-0000-4000-8000-000000000002'::uuid, 1, 0.1::numeric(18,10))::text,
  'it created the chat with computed totals (200K Haiku tokens at $0.50)');
select is(private.ingest_apply('10000000-0000-4000-8000-000000000002',
  '{"v":1,"kind":"turn","idempotency_key":"t-1-xxxxxx","sent_at":"2026-12-06T10:00:00Z","client":{},"data":{}}'),
  '{"duplicate": true}'::jsonb, 'the same idempotency key is a duplicate');

select private.ingest_apply('10000000-0000-4000-8000-000000000002',
  '{"v":1,"kind":"session_end","idempotency_key":"se-1-xxxxx","sent_at":"2026-12-06T12:00:00Z","client":{},
    "data":{"cli_session_id":"db-cli-1","ended_at":"2026-12-06T12:00:00Z","end_reason":"new",
            "totals":{"input_tokens":9,"output_tokens":9,"cache_read_tokens":9,"cache_write_5m_tokens":9,"cache_write_1h_tokens":9,"user_turns":9}}}');
select private.ingest_apply('10000000-0000-4000-8000-000000000002',
  '{"v":1,"kind":"session_end","idempotency_key":"se-0-xxxxx","sent_at":"2026-12-06T11:00:00Z","client":{},
    "data":{"cli_session_id":"db-cli-1","ended_at":"2026-12-06T11:00:00Z","end_reason":"old",
            "totals":{"input_tokens":1,"output_tokens":1,"cache_read_tokens":1,"cache_write_5m_tokens":1,"cache_write_1h_tokens":1,"user_turns":1}}}');
select is((select row(c.input_tokens, c.user_turns, c.end_reason)::text from public.chats c where c.cli_session_id = 'db-cli-1'),
  row(9::bigint, 9, 'new')::text, 'an older session_end does not overwrite newer totals');

select lives_ok(
  $$update public.ingest_events set status = 'conflict' where idempotency_key = 'se-0-xxxxx'$$,
  'ingest_events.status accepts conflict');

-- Access to the new table -----------------------------------------------------
insert into auth.users (id, aud, role, email) values
  ('00000000-0000-4000-8000-00000000000c', 'authenticated', 'authenticated', 'other2@test.local');
set local role authenticated;
set local request.jwt.claims to '{"sub":"00000000-0000-4000-8000-00000000000c","role":"authenticated"}';
select is_empty('select 1 from public.model_price_tiers', 'a non-owner sees no model_price_tiers');
reset role;

select * from finish();
rollback;
