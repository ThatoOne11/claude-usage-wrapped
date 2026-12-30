import { describe, expect, it } from 'vitest';
import type { ChatRow, Raw } from './data';
import { mondayOf, sastDate, usd } from './format';
import { buildModel, buildWeeks, chatLabel, modelName, repoName, streak, versionOf, weekDays, weekLine, weekName, weekTips } from './model';

const chat = (o: Partial<ChatRow>): ChatRow => ({
  chat_id: 'c', title: 'A chat', source: 'laptop', role: 'other', parent_chat_id: null,
  started_at: '2026-12-01T08:00:00Z', day_sast: '2026-12-01', week_sast: '2026-11-30', cost_usd: 1, user_turns: 1, repo: null, ...o,
});
const raw = (o: Partial<Raw>): Raw => ({ reports: [], chats: [], runs: [], tickets: [], mix: [], compacts: [], rule: [], ...o });

describe('dates', () => {
  it('uses SAST for the calendar day and Monday weeks', () => {
    expect(sastDate('2026-12-06T22:30:00Z')).toBe('2026-12-07'); // 00:30 SAST Monday
    expect(mondayOf('2026-12-06')).toBe('2026-11-30');            // a Sunday belongs to the week before
    expect(mondayOf('2026-12-07')).toBe('2026-12-07');
  });
});

describe('labels', () => {
  it('names untitled chats by source', () => {
    expect(chatLabel(null, 'laptop')).toBe('Untitled laptop chat');
    expect(chatLabel('  ', 'cloud-default')).toBe('Untitled cloud chat');
    expect(chatLabel('Fix it', 'laptop')).toBe('Fix it');
  });
  it('shows the last part of the repo in lower case, or the #16 gap', () => {
    expect(repoName('you/Claude-Usage-Dashboard')).toBe('claude-usage-dashboard');
    expect(repoName('https://github.com/x/Repo.git')).toBe('repo');
    expect(repoName(null)).toBe('No repo recorded');
    expect(repoName('')).toBe('No repo recorded');
  });
  it('shortens model ids', () => {
    expect(modelName('claude-opus-5-5')).toBe('Opus 5.5');
    expect(modelName('claude-sonnet-5')).toBe('Sonnet 5');
    expect(modelName('mlx-community/qwen')).toBe('local models');
  });
  it('formats API-price value', () => {
    expect(usd(8011.83, 0)).toBe('$8,012');
    expect(usd(4.5)).toBe('$4.50');
  });
});

describe('weeks', () => {
  it('has every week from the first to the current one, gaps filled with zero', () => {
    const w = buildWeeks([chat({ week_sast: '2026-11-09', cost_usd: 3 }), chat({ week_sast: '2026-11-23', cost_usd: 2, source: 'cloud-default' })], '2026-12-08');
    expect(w.map((x) => x.w)).toEqual(['2026-11-09', '2026-11-16', '2026-11-23', '2026-11-30', '2026-12-07']);
    expect(w.map((x) => x.v)).toEqual([3, 0, 2, 0, 0]);
  });
  it('is empty with no chats', () => expect(buildWeeks([], '2026-12-08')).toEqual([]));
});

describe('skill versions', () => {
  it('puts a run in the window of its SAST start day (to is exclusive)', () => {
    expect(versionOf('2026-10-11')).toBe(0);
    expect(versionOf('2026-10-12')).toBe(1);
    expect(versionOf('2026-10-26')).toBe(2);
    expect(versionOf('2026-11-08')).toBe(2);
    expect(versionOf('2026-11-22')).toBe(3);
    expect(versionOf('2026-11-23')).toBe(4);
  });
});

describe('buildModel', () => {
  it('splits value by project, environment, chat type and model', () => {
    const m = buildModel(raw({
      chats: [
        chat({ chat_id: 'a', repo: 'o/Alpha', cost_usd: 10, source: 'cloud-default', role: 'orchestrator' }),
        chat({ chat_id: 'b', repo: null, cost_usd: 5, source: 'laptop' }),
        chat({ chat_id: 'c', repo: 'x/alpha', cost_usd: 1, source: 'cloud-side', role: 'builder', parent_chat_id: 'a' }),
      ],
      mix: [{ model: 'claude-opus-5-5', cost_usd: 15.5 }, { model: 'claude-haiku-5-5', cost_usd: 0.5 }],
    }), '2026-12-08');
    expect(m.total).toBe(16);
    expect(m.splits.repo).toEqual([['alpha', 11], ['No repo recorded', 5]]);
    expect(m.splits.source).toEqual([['Cloud · default', 10], ['Laptop', 5], ['Cloud · side', 1]]);
    expect(m.splits.role).toEqual([['Orchestrator', 10], ['Other', 5], ['Builder', 1]]);
    expect(m.splits.model).toEqual([['Opus 5.5', 15.5]]); // under $1 dropped
    expect(m.topChats[0]).toEqual({ id: 'a', title: 'A chat', day: '2026-12-01', v: 10 });
  });

  it('builds runs with their builder chats, a median and version averages', () => {
    const m = buildModel(raw({
      chats: [chat({ chat_id: 'o1' }), chat({ chat_id: 'k1', parent_chat_id: 'o1', title: null, source: 'cloud-default', cost_usd: 7 })],
      runs: [
        { chat_id: 'o1', title: 'Big', source: 'laptop', started_at: '', day_sast: '2026-10-01', wall_seconds: 60, builders: 1, own_cost_usd: 900, descendants_cost_usd: 100, total_cost_usd: 1000 },
        { chat_id: 'o2', title: 'Small', source: 'laptop', started_at: '', day_sast: '2026-12-01', wall_seconds: 60, builders: 0, own_cost_usd: 50, descendants_cost_usd: 0, total_cost_usd: 50 },
        { chat_id: 'o3', title: 'Mid', source: 'laptop', started_at: '', day_sast: '2026-12-02', wall_seconds: 60, builders: 0, own_cost_usd: 70, descendants_cost_usd: 0, total_cost_usd: 70 },
      ],
    }), '2026-12-08');
    expect(m.runs.map((r) => r.id)).toEqual(['o1', 'o3', 'o2']);
    expect(m.runMed).toBe(70);
    expect(m.versions[0]!.avg).toBe(1000);
    expect(m.versions[4]!.avg).toBe(60);
    expect(m.tips.runs.tips.map((t) => [t.say, t.big])).toEqual([
      ['Typical chat', '$70'], ['Builders per chat', '1 → 0'], ['Passed 40 prompts', '—'],
    ]);
    expect(m.tips.runs.say).toBe('The biggest one cost 14× a typical one.');
  });

  it('takes the auto-compact mark from the middle of the sizes', () => {
    const m = buildModel(raw({
      chats: [chat({ chat_id: 'z', title: null, source: 'cloud-default' })],
      compacts: [300000, 367000, 482000].map((t, i) => ({ compaction_id: `k${i}`, chat_id: 'z', occurred_at: `2026-12-0${i + 1}T10:00:00Z`, day_sast: `2026-12-0${i + 1}`, pre_tokens: t })),
    }), '2026-12-08');
    expect(m.mid).toBe(367000);
    expect(m.sizeRange).toEqual([300000, 482000]);
    expect(m.compacts[0]!.title).toBe('Untitled cloud chat');
  });

  it('copes with no data at all', () => {
    const m = buildModel(raw({}), '2026-12-08');
    expect(m.weeks).toEqual([]);
    expect(m.total).toBe(0);
    expect(Object.values(m.tips).every((t) => t.tips.length === 3 && t.say.length > 0)).toBe(true);
    expect(weekTips(m, 0).tips).toHaveLength(3);
  });
});

describe('insights: exactly 3 short fact cards and one line', () => {
  // Week of 23 Nov: $5 (Mon) + $40 (Sat). Week of 30 Nov: $10 Mon, $2 Tue, $50 Sat. Today = Wed 9 Dec.
  const days: [string, number][] = [['2026-11-23', 5], ['2026-11-28', 40], ['2026-11-30', 10], ['2026-12-01', 2], ['2026-12-05', 50], ['2026-12-07', 3], ['2026-12-08', 4]];
  const m = buildModel(raw({
    chats: days.map(([d, v], i) => chat({ chat_id: `c${i}`, day_sast: d, week_sast: mondayOf(d), started_at: d + 'T08:00:00Z', cost_usd: v, repo: i % 2 ? 'o/a' : null })),
    mix: [{ model: 'claude-opus-5-5', cost_usd: 100 }, { model: 'claude-sonnet-5', cost_usd: 14 }],
    compacts: [200000, 380000, 400000].map((t, i) => ({ compaction_id: `k${i}`, chat_id: 'c0', occurred_at: `2026-12-0${i + 6}T10:00:00Z`, day_sast: `2026-12-0${i + 6}`, pre_tokens: t })),
    rule: [{ prompts_before: 12, passed_40: false, orchestrators_known: 2 }, { prompts_before: 50, passed_40: true, orchestrators_known: 2 }],
  }), '2026-12-09');

  it('lists the 7 days of a week, marking days after today', () => {
    const d = weekDays(m, 2);
    expect(d.map((x) => x.d)).toEqual(['2026-12-07', '2026-12-08', '2026-12-09', '2026-12-10', '2026-12-11', '2026-12-12', '2026-12-13']);
    expect(d.map((x) => x.v)).toEqual([3, 4, 0, 0, 0, 0, 0]);
    expect(d.map((x) => x.future)).toEqual([false, false, false, true, true, true, true]);
  });

  it('names weeks and compares them with the week before', () => {
    expect([weekName(m, 2), weekName(m, 1), weekName(m, 0)]).toEqual(['This week', 'Last week', 'Week of 23 Nov']);
    expect(weekLine(m, 1)).toBe('1.4× the week before');
    expect(weekLine(m, 0)).toBe('Your first recorded week');
  });

  it('counts the streak back from yesterday when today has nothing yet', () => {
    expect(streak(m)).toBe(2); // 7 and 8 Dec
  });

  it('Overview: days off, biggest day and streak for the week shown', () => {
    const t = weekTips(m, 1);
    expect(t.tips).toEqual([
      { tone: 'win', big: '4 of 7', say: 'Days off' },
      { tone: 'tip', big: 'Sat $50', say: 'Biggest day' },
      { tone: 'win', big: '2 days', say: 'Streak' },
    ]);
    expect(t.say).toBe('Saturday alone cost more than the whole week before.');
    expect(weekTips(m, 2).tips[0]).toEqual({ tone: 'tip', big: '3 of 7', say: 'Days so far' });
  });

  it('days before the first chat are not days off, and the first week has no week before', () => {
    const d = weekDays(m, 0);
    expect(d.map((x) => x.before)).toEqual([false, false, false, false, false, false, false]); // first chat is Mon 23 Nov
    const late = buildModel(raw({ chats: [chat({ day_sast: '2026-11-26', week_sast: '2026-11-23', cost_usd: 9 })] }), '2026-12-09');
    expect(weekDays(late, 0).filter((x) => x.before).map((x) => x.d)).toEqual(['2026-11-23', '2026-11-24', '2026-11-25']);
    expect(weekTips(late, 0).tips[0]).toEqual({ tone: 'win', big: '3 of 4', say: 'Days off' });
    expect(weekLine(late, 0)).toBe('Your first recorded week');
    expect(late.first).toBe('2026-11-26');
  });

  it('Overview: a fresh week with nothing spent yet looks back at last week', () => {
    const fresh = buildModel(raw({ chats: [chat({ day_sast: '2026-12-05', week_sast: '2026-11-30', cost_usd: 20 })] }), '2026-12-07');
    const t = weekTips(fresh, 1);
    expect(weekLine(fresh, 1)).toBe('Nothing yet. Fresh week.');
    expect(t.tips.map((x) => [x.say, x.big])).toEqual([['Last week', '$20'], ['Days off last week', '1 of 2'], ['Streak', 'Paused']]);
    expect(t.say).toBe('Fresh week. Nothing spent yet.');
  });

  it('Spending, Chats and Size: 3 cards each, short labels', () => {
    expect(m.tips.spending.tips.map((x) => [x.say, x.big])).toEqual([['Untagged (no repo)', '61%'], ['On Opus 5.5', '88%'], ['Top 5 chats', '96%']]);
    expect(m.tips.spending.say).toBe('Your priciest chat, on 5 Dec, cost $50: 44% of everything.');
    expect(m.tips.runs.tips[2]).toEqual({ tone: 'warn', big: '1 of 2', say: 'Passed 40 prompts' });
    expect(m.tips.runs.say).toBe('1 orchestrator chat passed 40 prompts. Hand off sooner.');
    expect(m.tips.size.tips.map((x) => [x.say, x.big])).toEqual([['Passed 380K', '2 of 3'], ['Biggest', '400K'], ['Compacts this week', '2']]);
    expect(m.tips.size.say).toBe('Start a fresh chat around 300K to skip a compact.');
    for (const t of [weekTips(m, 1), m.tips.spending, m.tips.runs, m.tips.size]) {
      expect(t.tips).toHaveLength(3);
      for (const f of t.tips) expect(f.say.length + f.big.length).toBeLessThan(30);
      expect(t.say.length).toBeLessThan(90);
    }
  });
});
