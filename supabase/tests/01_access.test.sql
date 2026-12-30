-- owner-only read. anon gets nothing, a second auth user gets
-- nothing, the owner reads everything, nobody but service_role writes.
begin;
create extension if not exists pgtap with schema extensions;
select plan(40);

-- Fixtures (as postgres, which bypasses RLS) ---------------------------
insert into auth.users (id, aud, role, email) values
  ('00000000-0000-4000-8000-00000000000a', 'authenticated', 'authenticated', 'owner@test.local'),
  ('00000000-0000-4000-8000-00000000000b', 'authenticated', 'authenticated', 'other@test.local');
insert into private.app_owner (user_id) values ('00000000-0000-4000-8000-00000000000a');

insert into public.sources (id, name, key_hash)
values ('10000000-0000-4000-8000-000000000001', 'laptop', repeat('a', 64));
insert into public.chats (id, cli_session_id, source_id, receipt_source)
values ('20000000-0000-4000-8000-000000000001', 'cli-1', '10000000-0000-4000-8000-000000000001', 'hook');
insert into public.turns (chat_id, turn_key, turn_index)
values ('20000000-0000-4000-8000-000000000001', 'prompt-1', 0);
insert into public.compactions (chat_id, trigger, occurred_at, dedupe_key)
values ('20000000-0000-4000-8000-000000000001', 'auto', now(), 'c-1');
insert into public.transcript_chunks (chat_id, start_offset, end_offset, sha256, object_path)
values ('20000000-0000-4000-8000-000000000001', 0, 100, repeat('b', 64), 'cli-1/0.jsonl');
insert into public.ingest_events (source_id, kind, idempotency_key, payload)
values ('10000000-0000-4000-8000-000000000001', 'turn', 'idem-1', '{}');
insert into storage.objects (bucket_id, name) values ('transcripts', 'cli-1/0.jsonl');

select is(
  (select public from storage.buckets where id = 'transcripts'), false,
  'transcripts bucket exists and is private');
select is(
  (select count(*)::int from pg_class c join pg_namespace n on n.oid = c.relnamespace
    where n.nspname = 'public' and c.relkind in ('r', 'p') and not c.relrowsecurity), 0,
  'RLS is enabled on every table (including partitioned) in public');

-- anon: no access at all ----------------------------------------------
set local role anon;
set local request.jwt.claims to '{"role":"anon"}';
select throws_ok('select * from public.sources',           '42501', null, 'anon cannot select sources');
select throws_ok('select * from public.chats',             '42501', null, 'anon cannot select chats');
select throws_ok('select * from public.turns',             '42501', null, 'anon cannot select turns');
select throws_ok('select * from public.compactions',       '42501', null, 'anon cannot select compactions');
select throws_ok('select * from public.transcript_chunks', '42501', null, 'anon cannot select transcript_chunks');
select throws_ok('select * from public.ingest_events',     '42501', null, 'anon cannot select ingest_events');
select throws_ok('select * from public.model_prices',      '42501', null, 'anon cannot select model_prices');
select is_empty($$select 1 from storage.objects where bucket_id = 'transcripts'$$, 'anon cannot read the transcripts bucket');
select throws_ok(
  $$insert into public.ingest_events (source_id, kind, idempotency_key, payload)
    values ('10000000-0000-4000-8000-000000000001', 'turn', 'idem-anon', '{}')$$,
  '42501', null, 'anon cannot write');
select throws_ok(
  $$insert into storage.objects (bucket_id, name) values ('transcripts', 'anon/x.jsonl')$$,
  '42501', null, 'anon cannot upload to the transcripts bucket');
reset role;

-- a second auth user: sees nothing ---------------------------------------
set local role authenticated;
set local request.jwt.claims to '{"sub":"00000000-0000-4000-8000-00000000000b","role":"authenticated"}';
select is_empty('select 1 from public.sources',           'other user sees no sources');
select is_empty('select 1 from public.chats',             'other user sees no chats');
select is_empty('select 1 from public.turns',             'other user sees no turns');
select is_empty('select 1 from public.compactions',       'other user sees no compactions');
select is_empty('select 1 from public.transcript_chunks', 'other user sees no transcript_chunks');
select is_empty('select 1 from public.ingest_events',     'other user sees no ingest_events');
select is_empty('select 1 from public.model_prices',      'other user sees no model_prices');
select is_empty($$select 1 from storage.objects where bucket_id = 'transcripts'$$, 'other user cannot read the transcripts bucket');
select throws_ok(
  $$insert into public.ingest_events (source_id, kind, idempotency_key, payload)
    values ('10000000-0000-4000-8000-000000000001', 'turn', 'idem-other', '{}')$$,
  '42501', null, 'other user cannot write');
select throws_ok(
  $$insert into private.app_owner (user_id) values ('00000000-0000-4000-8000-00000000000b')$$,
  '42501', null, 'other user cannot make themselves the owner');
select throws_ok(
  $$insert into storage.objects (bucket_id, name) values ('transcripts', 'other/x.jsonl')$$,
  '42501', null, 'other user cannot upload to the transcripts bucket');
-- The Storage API sets storage.allow_delete_query before deleting, so RLS is
-- what stands between a user and the bucket; test that layer directly.
set local storage.allow_delete_query to 'true';
select lives_ok(
  $$delete from storage.objects where bucket_id = 'transcripts'$$,
  'other user delete on the bucket runs ...');
set local storage.allow_delete_query to 'false';
reset role;
select is((select count(*)::int from storage.objects where bucket_id = 'transcripts'), 1,
  '... but removes nothing');

-- the owner: reads everything, writes nothing -------------------------
set local role authenticated;
set local request.jwt.claims to '{"sub":"00000000-0000-4000-8000-00000000000a","role":"authenticated"}';
select isnt_empty('select 1 from public.sources',           'owner reads sources');
select isnt_empty('select 1 from public.chats',             'owner reads chats');
select isnt_empty('select 1 from public.turns',             'owner reads turns');
select isnt_empty('select 1 from public.compactions',       'owner reads compactions');
select isnt_empty('select 1 from public.transcript_chunks', 'owner reads transcript_chunks');
select isnt_empty('select 1 from public.ingest_events',     'owner reads ingest_events');
select isnt_empty('select 1 from public.model_prices',      'owner reads model_prices');
select isnt_empty($$select 1 from storage.objects where bucket_id = 'transcripts'$$, 'owner reads the transcripts bucket');
select throws_ok(
  $$insert into public.ingest_events (source_id, kind, idempotency_key, payload)
    values ('10000000-0000-4000-8000-000000000001', 'turn', 'idem-owner', '{}')$$,
  '42501', null, 'owner cannot write (writes are service-role only)');
select throws_ok($$update public.chats set title = 'x'$$, '42501', null, 'owner cannot update');
select throws_ok('select * from private.app_owner', '42501', null, 'owner cannot read the owner table directly');
select throws_ok(
  $$insert into private.app_owner (user_id) values ('00000000-0000-4000-8000-00000000000a')$$,
  '42501', null, 'owner cannot write the owner table');
select throws_ok(
  $$insert into storage.objects (bucket_id, name) values ('transcripts', 'owner/x.jsonl')$$,
  '42501', null, 'owner cannot upload to the transcripts bucket');
reset role;

-- service_role: can write -----------------------------------------------
set local role service_role;
select lives_ok(
  $$insert into public.ingest_events (source_id, kind, idempotency_key, payload)
    values ('10000000-0000-4000-8000-000000000001', 'turn', 'idem-svc', '{}')$$,
  'service_role can insert');
select is((select count(*)::int from public.ingest_events), 2, 'service_role reads all rows');
reset role;

select * from finish();
rollback;
