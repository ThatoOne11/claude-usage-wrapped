-- one compaction (boundary uuid) is stored once across chats.
begin;
create extension if not exists pgtap with schema extensions;
select plan(11);

insert into public.sources (id, name, key_hash)
values ('10000000-0000-4000-8000-000000000009', 'test-src-9', repeat('e', 64));

create function pg_temp.compact(p_key text, p_cli text, p_dedupe text, p_pre bigint) returns jsonb
language sql as $$
  select private.ingest_apply('10000000-0000-4000-8000-000000000009', jsonb_build_object(
    'v', 1, 'kind', 'compact', 'idempotency_key', p_key, 'sent_at', '2026-12-06T21:51:00Z',
    'client', '{"cc_version":"2.1.340"}'::jsonb,
    'data', jsonb_build_object('cli_session_id', p_cli, 'trigger', 'auto',
              'occurred_at', '2026-12-06T21:50:53Z', 'dedupe_key', p_dedupe,
              'pre_tokens', p_pre, 'context_window', 1000000, 'model', 'claude-opus-5-5')));
$$;

-- The parent chat's compaction.
select is(pg_temp.compact('compact:parent-9:e94b40c9-0000-4000-8000-000000000001', 'parent-9',
                          'e94b40c9-0000-4000-8000-000000000001', 369076)->>'status',
  'processed', 'the first compaction is stored');

-- The forked chat re-sends the same boundary under its own session id.
select is(pg_temp.compact('compact:fork-9:e94b40c9-0000-4000-8000-000000000001', 'fork-9',
                          'e94b40c9-0000-4000-8000-000000000001', 369076),
  '{"duplicate": true}'::jsonb, 'the same boundary under another chat is a duplicate');
select is((select count(*)::int from public.compactions where dedupe_key = 'e94b40c9-0000-4000-8000-000000000001'),
  1, 'it is stored once');
select is((select c.cli_session_id from public.compactions k join public.chats c on c.id = k.chat_id
            where k.dedupe_key = 'e94b40c9-0000-4000-8000-000000000001'),
  'parent-9', 'the first row (the parent''s) is kept');
select is((select row(status, error)::text from public.ingest_events
            where idempotency_key = 'compact:fork-9:e94b40c9-0000-4000-8000-000000000001'),
  row('processed', 'duplicate_compaction')::text, 'the repeat is logged as a duplicate ingest event');

select is(pg_temp.compact('compact:fork-9:upper', 'fork-9', 'E94B40C9-0000-4000-8000-000000000001', 369076),
  '{"duplicate": true}'::jsonb, 'the boundary uuid is matched case-insensitively');

select is(pg_temp.compact('compact:parent-9:again', 'parent-9', 'e94b40c9-0000-4000-8000-000000000001', 369076),
  '{"duplicate": true}'::jsonb, 'a repeat under the same chat with a new idempotency key is a duplicate too');

-- The fork's own, later compaction is stored.
select is(pg_temp.compact('compact:fork-9:f00', 'fork-9', 'f0000000-0000-4000-8000-000000000002', 512000)->>'status',
  'processed', 'a different boundary under the forked chat is stored');

-- The hook's fallback key is per chat: equal offsets in two chats are two compactions.
select is(pg_temp.compact('compact:parent-9:pc', 'parent-9', 'precompact:4096', 1000)->>'status',
  'processed', 'a fallback precompact key is stored');
select is(pg_temp.compact('compact:fork-9:pc', 'fork-9', 'precompact:4096', 2000)->>'status',
  'processed', 'the same fallback key under another chat is a different compaction');
select is((select count(*)::int from public.compactions k join public.chats c on c.id = k.chat_id
            where c.cli_session_id in ('parent-9', 'fork-9')),
  4, 'four compactions in all: the shared boundary once, the fork''s own, two fallbacks');

select * from finish();
rollback;
