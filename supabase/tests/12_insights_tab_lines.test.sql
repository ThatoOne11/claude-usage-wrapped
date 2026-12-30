-- insights_reports.tab_lines, one "Claude says" line per tab.
-- Additive: old rows read as {}; only a JSON object is stored; the owner
-- reads it through the same RLS as the rest of the row.
begin;
create extension if not exists pgtap with schema extensions;
select plan(9);

insert into auth.users (id, aud, role, email) values
  ('00000000-0000-4000-8000-0000000019aa', 'authenticated', 'authenticated', 'owner19@test.local'),
  ('00000000-0000-4000-8000-0000000019bb', 'authenticated', 'authenticated', 'other19@test.local');
insert into private.app_owner (user_id) values ('00000000-0000-4000-8000-0000000019aa');

select has_column('public', 'insights_reports', 'tab_lines', 'tab_lines exists');
select col_type_is('public', 'insights_reports', 'tab_lines', 'jsonb', 'tab_lines is jsonb');
select col_not_null('public', 'insights_reports', 'tab_lines', 'tab_lines is not null');

-- A report written the old way (no tab_lines) is still valid and reads as {}.
insert into public.insights_reports (week_start, summary) values ('2026-11-23', 'Old shape.');
select is((select tab_lines from public.insights_reports where week_start = '2026-11-23'), '{}'::jsonb,
          'a report without tab_lines gets {}');

select throws_ok($$insert into public.insights_reports (week_start, summary, tab_lines) values ('2026-11-16', 'x', '["s"]')$$,
                 '23514', null, 'an array is refused');
select throws_ok($$insert into public.insights_reports (week_start, summary, tab_lines) values ('2026-11-16', 'x', '"s"')$$,
                 '23514', null, 'a string is refused');

insert into public.insights_reports (week_start, summary, tab_lines)
values ('2026-11-30', 'New shape.', '{"spending":"Spending: $40.","chats":"3 chats.","size":"Compacts near 160K."}');

set local role authenticated;
set local request.jwt.claims to '{"sub":"00000000-0000-4000-8000-0000000019aa","role":"authenticated"}';
select is((select tab_lines->>'size' from public.insights_reports where week_start = '2026-11-30'),
          'Compacts near 160K.', 'owner reads the tab lines');
select throws_ok($$update public.insights_reports set tab_lines = '{}'$$, '42501', null, 'owner cannot change them');
reset role;

set local role authenticated;
set local request.jwt.claims to '{"sub":"00000000-0000-4000-8000-0000000019bb","role":"authenticated"}';
select is_empty('select tab_lines from public.insights_reports', 'another user sees no tab lines');
reset role;

select * from finish();
rollback;
