-- the weekly report also writes one short "Claude says" line per
-- dashboard tab (spending, chats, size). Stored on the week's report row.
--
-- Additive only: a new column with a default, so every existing report stays
-- valid (it reads as {} and the dashboard falls back to its rule-based line).
-- Shape (keys, 1-160 chars each) is checked by the insights Edge Function;
-- the table only insists on a JSON object. RLS, the owner_select policy and
-- the grants from 0012 cover the new column as is (table-level grants, no
-- view or function selects insights_reports columns by name).

alter table public.insights_reports
  add column if not exists tab_lines jsonb not null default '{}'::jsonb;
alter table public.insights_reports drop constraint if exists insights_reports_tab_lines_check;
alter table public.insights_reports
  add constraint insights_reports_tab_lines_check check (jsonb_typeof(tab_lines) = 'object');

comment on column public.insights_reports.tab_lines is
  'Claude''s one-line note per tab (#19): {"spending"?, "chats"?, "size"?: text <= 160 chars}. {} when the report has none.';
