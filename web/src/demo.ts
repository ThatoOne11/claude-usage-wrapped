// Sample data for demo mode (`npm run demo`). Everything here is invented: the projects, titles and
// amounts belong to nobody. It is generated from a fixed seed and a fixed "today", so every run (and
// every screenshot) looks the same.
import type { ChatRow, CompactRow, MixRow, Raw, RuleRow, RunRow, SizePoint } from './data';
import { addDays, dow, mondayOf } from './format';
import { ORCHESTRATOR_VERSIONS } from './skills';

export const DEMO_TODAY = '2026-12-10';
const FIRST_DAY = '2026-09-07';

/** Small seeded random number generator (mulberry32). */
function rng(seed: number): () => number {
  let a = seed;
  return () => {
    a = (a + 0x6d2b79f5) | 0;
    let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

const REPOS = ['recipe-box', 'trail-notes', 'portfolio-site', 'plant-care', 'chess-clock'];
const SOURCES = ['laptop', 'cloud-default', 'cloud-work', 'cloud-side'];
const TITLES = [
  'Add search to the recipe list', 'Fix the login redirect', 'Tidy up the settings page', 'Write tests for the importer',
  'Speed up the map screen', 'Dark mode for the portfolio', 'Watering reminders', 'Sort recipes by cooking time',
  'Fix the clock drifting on phones', 'Plan the photo upload', 'Offline trail maps', 'Clean up old CSS',
];
const GOALS = [
  'Plan and build the shopping list', 'Plan and build trail sharing', 'Rebuild the portfolio home page', 'Plan the plant photo diary',
  'Move recipes to the new database', 'Plan and build chess clock presets', 'Offline mode, start to finish',
];
// Builder chats per goal and the cost of each, before the skill and after every version of it.
const PLAN = [
  { builders: 7, each: 21, own: 38 }, { builders: 5, each: 15, own: 24 }, { builders: 4, each: 13, own: 17 },
  { builders: 3, each: 11, own: 12 }, { builders: 3, each: 8, own: 9 },
];

const round = (v: number): number => Math.round(v * 100) / 100;

function build(): { raw: Raw; series: Map<string, SizePoint[]> } {
  const r = rng(11), pick = <T>(xs: readonly T[]): T => xs[Math.floor(r() * xs.length)]!;
  const chats: ChatRow[] = [], runs: RunRow[] = [], rule: RuleRow[] = [], compacts: CompactRow[] = [];
  const series = new Map<string, SizePoint[]>();
  let n = 0;

  const add = (d: string, c: Partial<ChatRow>): ChatRow => {
    const chat: ChatRow = {
      chat_id: `demo-${++n}`, title: pick(TITLES), source: pick(SOURCES), role: 'other', parent_chat_id: null,
      started_at: `${d}T08:00:00Z`, day_sast: d, week_sast: mondayOf(d), cost_usd: round(1 + r() * r() * 26),
      user_turns: 3 + Math.floor(r() * 24), repo: r() < 0.08 ? null : `you/${pick(REPOS)}`, ...c,
    };
    chats.push(chat);
    return chat;
  };

  const compact = (c: ChatRow, tokens: number): void => {
    const start = Date.parse(c.started_at), steps = 24;
    const pts: SizePoint[] = [];
    for (let i = 0; i < steps; i++) {
      const grown = 28000 + (tokens - 28000) * ((i / steps) ** 1.15) * (0.96 + r() * 0.08);
      pts.push({ at: new Date(start + i * 5 * 60000).toISOString(), context_tokens: Math.round(grown) });
    }
    series.set(c.chat_id, pts);
    compacts.push({
      compaction_id: `k-${c.chat_id}`, chat_id: c.chat_id, day_sast: c.day_sast, pre_tokens: tokens,
      occurred_at: new Date(start + steps * 5 * 60000).toISOString(),
    });
  };

  // Everyday chats: more on weekdays, a few weekends, and one week off.
  for (let d = FIRST_DAY; d <= DEMO_TODAY; d = addDays(d, 1)) {
    if (d >= '2026-10-05' && d <= '2026-10-09') continue;
    const weekend = dow(d) === 'Sat' || dow(d) === 'Sun';
    if (weekend && r() < 0.6) continue;
    const count = weekend ? 1 : 1 + Math.floor(r() * 3);
    for (let i = 0; i < count; i++) add(d, {});
  }

  // One planned goal most weeks: an orchestrator chat and the builder chats it started.
  let goal = 0;
  for (let w = FIRST_DAY; w <= DEMO_TODAY; w = addDays(w, 7)) {
    if (w === '2026-10-05') continue;
    const d = addDays(w, 1 + Math.floor(r() * 2));
    const v = ORCHESTRATOR_VERSIONS.findIndex((x) => (x.from == null || d >= x.from) && (x.to == null || d < x.to));
    const p = PLAN[v]!, repo = `you/${pick(REPOS)}`, title = GOALS[goal++ % GOALS.length]!;
    const prompts = Math.round((v === 0 ? 46 : 34 - v * 3) + r() * 6);
    const o = add(d, { title, role: 'orchestrator', source: 'cloud-default', repo, cost_usd: round(p.own * (0.8 + r() * 0.4)), user_turns: prompts });
    const count = Math.max(2, p.builders + Math.round(r() * 2 - 1));
    let kids = 0;
    for (let i = 1; i <= count; i++) {
      kids += add(d, {
        title: `Builder ${i}: ${title.replace(/^Plan (and build )?(the )?/, '').toLowerCase()}`, role: 'builder', parent_chat_id: o.chat_id,
        source: 'cloud-default', repo, cost_usd: round(p.each * (0.7 + r() * 0.6)), user_turns: 4 + Math.floor(r() * 8),
      }).cost_usd;
    }
    runs.push({
      chat_id: o.chat_id, title: o.title, source: o.source, started_at: o.started_at, day_sast: d, wall_seconds: 5400,
      builders: count, own_cost_usd: o.cost_usd, descendants_cost_usd: round(kids), total_cost_usd: round(o.cost_usd + kids),
    });
    rule.push({ prompts_before: prompts, passed_40: prompts > 40, orchestrators_known: 0 });
    if (r() < 0.75) compact(o, 150000 + Math.round(r() * 260) * 1000);
  }
  for (const x of rule) x.orchestrators_known = rule.length;
  chats.filter((c) => c.role === 'other' && c.cost_usd > 15).slice(-5).forEach((c) => compact(c, 170000 + Math.round(r() * 170) * 1000));

  const total = chats.reduce((a, c) => a + c.cost_usd, 0);
  const mix: MixRow[] = [['claude-opus-5-5', 0.71], ['claude-sonnet-5-5', 0.22], ['claude-haiku-5-5', 0.07]]
    .map(([model, share]) => ({ model: model as string, cost_usd: round(total * (share as number)) }));

  const lastWeek = addDays(mondayOf(DEMO_TODAY), -7);
  const covered = chats.filter((c) => c.week_sast === lastWeek);
  const cost = round(covered.reduce((a, c) => a + c.cost_usd, 0));
  const raw: Raw = {
    chats, runs, rule, mix, compacts, tickets: [],
    reports: [{
      week_start: lastWeek,
      summary: `${covered.length} chats last week. A little lighter than the week before.`,
      sections: [{ title: 'What changed', body: 'A planned goal now starts about 3 builder chats. In September it was closer to 8.' }],
      suggestions: [{ skill: 'orchestrator', change: 'Start a fresh chat after about 30 prompts.', why: 'Long chats keep filling up and compacting.', status: 'proposed', proposal: 'demo' }],
      chats_covered: covered.length, cost_covered: cost, updated_at: `${addDays(lastWeek, 7)}T05:00:00Z`, tab_lines: {},
    }],
  };
  return { raw, series };
}

const demo = build();
export const demoRaw = (): Raw => demo.raw;
export const demoSeries = async (chatId: string): Promise<SizePoint[]> => demo.series.get(chatId) ?? [];
