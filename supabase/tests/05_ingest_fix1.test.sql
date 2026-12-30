-- 
begin;
create extension if not exists pgtap with schema extensions;
select plan(4);

-- Every Haiku 5.5 price row has its >100K long-prompt tier. A new
-- model_prices row for it without a tier would price long prompts ~5x low.
select is_empty(
  $$select mp.model || ' ' || mp.effective_from from public.model_prices mp
     where mp.model = 'claude-haiku-5-5'
       and not exists (select 1 from public.model_price_tiers t
                        where t.model = mp.model and t.effective_from = mp.effective_from
                          and t.above_prompt_tokens = 100000)$$,
  'every claude-haiku-5-5 price row has a >100K tier row');

-- B3 at the DB level: receipt baseline + a later turn.
insert into public.sources (id, name, key_hash)
values ('10000000-0000-4000-8000-000000000003', 'test-src-b3', repeat('d', 64));
select private.ingest_apply('10000000-0000-4000-8000-000000000003',
  '{"v":1,"kind":"receipt","idempotency_key":"r-b3-xxxx","sent_at":"2026-12-01T00:00:00Z","client":{},
    "data":{"cli_session_id":"db-b3","last_seen_at":"2026-11-20T00:00:00Z",
            "totals":{"input_tokens":100,"output_tokens":100,"cache_read_tokens":0,"cache_write_5m_tokens":0,
                      "cache_write_1h_tokens":0,"user_turns":10,"cost_usd":2.5,"cost_basis":"list"}}}');
select private.ingest_apply('10000000-0000-4000-8000-000000000003',
  '{"v":1,"kind":"turn","idempotency_key":"t-b3-xxxx","sent_at":"2026-12-06T00:00:00Z","client":{},
    "data":{"cli_session_id":"db-b3","turn_key":"k","turn_index":10,"ended_at":"2026-12-06T00:00:00Z",
            "requests":[{"model":"claude-sonnet-5-5","input_tokens":1000000,"output_tokens":0}]}}');
select is((select row(c.user_turns, c.input_tokens, c.cost_usd, c.cost_basis)::text from public.chats c where c.cli_session_id = 'db-b3'),
  row(11, 1000100::bigint, 4.5::numeric(18,10), 'list')::text,
  'a later turn adds to the receipt baseline and keeps list');

select is(to_regprocedure('private.ingest_apply_totals(uuid, timestamptz, jsonb, numeric, text, text)'), null,
  'the old snapshot function is gone');
select is(
  (select count(*)::int from pg_proc p join pg_namespace n on n.oid = p.pronamespace
    where n.nspname = 'private' and p.proname in ('ingest_set_baseline', 'ingest_recompute_totals')
      and (has_function_privilege('anon', p.oid, 'EXECUTE') or has_function_privilege('authenticated', p.oid, 'EXECUTE'))),
  0, 'new functions are not executable by anon or authenticated');

select * from finish();
rollback;
