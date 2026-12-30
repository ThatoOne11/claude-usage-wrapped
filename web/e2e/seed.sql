-- Smoke-test data for the LOCAL stack only (web/e2e/run-smoke.sh loads it after `supabase test db`).
-- Never run against production. Deterministic and safe to load twice.
begin;

insert into public.sources (id, name, key_hash) values
  ('5e000000-0000-4000-8000-000000000001', 'laptop',            repeat('1', 64)),
  ('5e000000-0000-4000-8000-000000000002', 'cloud-default',     repeat('2', 64)),
  ('5e000000-0000-4000-8000-000000000003', 'cloud-work', repeat('3', 64)),
  ('5e000000-0000-4000-8000-000000000004', 'cloud-side',   repeat('4', 64))
on conflict do nothing;

-- ~1 chat a day from 1 Sep to 6 Dec 2026 (with a quiet stretch), mixed sources, some with repos and ticket numbers.
insert into public.chats (id, cli_session_id, source_id, title, repo, receipt_source, first_seen_at, last_seen_at, ended_at,
                          last_model, output_tokens, cost_usd, user_turns)
select ('5c000000-0000-4000-8000-' || lpad(i::text, 12, '0'))::uuid,
       'seed-' || i,
       ('5e000000-0000-4000-8000-00000000000' || (1 + i % 4))::uuid,
       case when i % 9 = 0 then null
            when i % 5 = 0 then 'Fix ticket ' || (2400 + i % 7) || ' tests'
            else 'Seed chat ' || i end,
       case when i % 4 = 1 then null                       -- laptop: no repo (#16)
            when i % 3 = 0 then 'you/claude-usage-dashboard'
            else 'you/recipe-box' end,
       case when i % 4 = 1 then 'hook' else 'backfill' end,
       d + interval '9 hours', d + interval '10 hours', d + interval '10 hours',
       case when i % 6 = 0 then 'claude-sonnet-5-5' else 'claude-opus-5-5' end,
       1000 * i,
       round((2 + (abs(hashtext('c' || i)) % 9000) / 100.0 * (1 + (d >= '2026-11-23')::int * 2))::numeric, 2),
       3 + i % 20
  from generate_series(1, 97) as i,
       lateral (select date '2026-09-01' + (i - 1) as d) x
 where not (d between '2026-10-05' and '2026-10-15')       -- a quiet stretch: empty weeks show as gaps
on conflict do nothing;

-- Orchestrators: 8 seed chats get builder chats (one per version window and a big outlier).
insert into public.chats (id, cli_session_id, source_id, title, repo, parent_chat_id, receipt_source, first_seen_at, last_seen_at, ended_at,
                          last_model, output_tokens, cost_usd, user_turns)
select ('5b000000-0000-4000-8000-' || lpad((o * 100 + k)::text, 12, '0'))::uuid,
       'seed-b-' || o || '-' || k,
       '5e000000-0000-4000-8000-000000000002',
       'Builder ' || k || ' for #' || (2400 + o),
       'you/recipe-box',
       ('5c000000-0000-4000-8000-' || lpad(o::text, 12, '0'))::uuid,
       'backfill',
       (date '2026-09-01' + (o - 1)) + interval '9 hours 30 minutes' + k * interval '5 minutes',
       (date '2026-09-01' + (o - 1)) + interval '11 hours',
       (date '2026-09-01' + (o - 1)) + interval '11 hours',
       'claude-opus-5-5', 500, case when o = 30 then 60 + k * 9 else 8 + k * 3 end, 12
  from unnest(array[20, 30, 58, 68, 70, 80, 90, 95]) as o,
       generate_series(1, 12) as k
 where k <= case when o = 30 then 12 else 3 end
on conflict do nothing;

-- Context sizes and auto-compacts for four recent chats (one on 6 Dec for the done test, one manual, ignored).
insert into public.turns (chat_id, turn_key, turn_index, started_at, ended_at, model, context_tokens, cost_usd)
select ('5c000000-0000-4000-8000-' || lpad(c::text, 12, '0'))::uuid, 'p' || t, t,
       (date '2026-09-01' + (c - 1)) + interval '9 hours' + t * interval '4 minutes',
       (date '2026-09-01' + (c - 1)) + interval '9 hours' + t * interval '4 minutes' + interval '1 minute',
       'claude-opus-5-5', least(peak, 40000 + t * (peak - 40000) / 20), 0.1
  from (values (90, 241626), (93, 482000), (95, 187000), (97, 367412)) as v(c, peak),
       generate_series(0, 20) as t
on conflict do nothing;
insert into public.compactions (chat_id, trigger, occurred_at, pre_tokens, dedupe_key)
select ('5c000000-0000-4000-8000-' || lpad(c::text, 12, '0'))::uuid, trg,
       (date '2026-09-01' + (c - 1)) + interval '10 hours' + interval '30 minutes', tokens, 'seed-k-' || c || trg
  from (values (90, 241626, 'auto'), (93, 482000, 'auto'), (95, 187000, 'auto'), (97, 367412, 'auto'), (96, 300000, 'manual')) as v(c, tokens, trg)
on conflict do nothing;

-- #7: two weekly reports (the newest is shown first; the other is an older week).
insert into public.insights_reports (week_start, summary, sections, suggestions, model, chats_covered, cost_covered, updated_at, tab_lines)
values ('2026-11-30', 'Last week: 7 chats worth $412, about the same as the week before.',
        '[{"title":"What changed","body":"Two long chats passed 40 prompts.\nIdle cache rebuilds cost $9."}]',
        '[{"skill":"orchestrator","change":"Hand off to a new chat after 35 prompts.","why":"2 orchestrator chats passed 40 prompts.","status":"proposed","proposal":"seed-1"}]',
        'claude-opus-5-5', 7, 412, '2026-12-07T05:04:00Z', '{}'),
       -- #19: a line the dashboard must not use (not the newest report).
       ('2026-11-23', 'The week of 23 Nov: 6 chats worth $398.', '[]', '[]', 'claude-opus-5-5', 6, 398, '2026-11-30T05:04:00Z',
        '{"size":"An older line: only the newest report is used."}')
on conflict (week_start) do update set tab_lines = excluded.tab_lines;

-- #19: the newest report is about last week (SAST, from the real clock, as the dashboard is), with
-- lines for Spending and Chats and none for Size, so Size keeps its rule-based line.
insert into public.insights_reports (week_start, summary, model, chats_covered, cost_covered, tab_lines)
values ((date_trunc('week', now() at time zone 'Africa/Johannesburg'))::date - 7,
        'Seeded report for last week.', 'claude-opus-5-5', 0, 0,
        '{"spending":"Last week: $412, most of it on this dashboard.","chats":"Last week: 2 orchestrator chats, 5 builder chats."}')
on conflict (week_start) do update set tab_lines = excluded.tab_lines;

commit;
