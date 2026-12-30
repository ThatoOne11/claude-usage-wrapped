-- 0009_ingest_events_chat_source.sql 
--
-- The backfill key sends old chats on behalf of where they happened
-- (data.source = laptop / cloud-*). Audit trail: ingest_events.source_id
-- stays the SENDING key's source (backfill), and this column holds the
-- source of the chat the event was applied to. Null for every other key
-- (the chat's source is then the key's own, or the chat's existing one).
--
-- Additive: one nullable column, no function changes. The receiver
-- (supabase/functions/ingest/handler.ts) fills it in the same transaction.

alter table public.ingest_events
  add column if not exists chat_source_id uuid references public.sources (id);

comment on column public.ingest_events.chat_source_id is
  'Backfill key only: source of the chat this event was applied to (data.source, or the chat''s existing source). source_id is the sending key''s source.';

create index if not exists ingest_events_chat_source_id_idx
  on public.ingest_events (chat_source_id) where chat_source_id is not null;
