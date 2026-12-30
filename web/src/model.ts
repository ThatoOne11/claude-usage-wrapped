// Turns the view rows into what each tab shows. Pure functions, no DOM, so they can be unit tested.
import type { ChatRow, Raw, Report } from './data';
import { addDays, day, dow, mondayOf, pct, plural, tok, usd } from './format';
import { ORCHESTRATOR_VERSIONS, type SkillVersion } from './skills';

export type Split = 'repo' | 'source' | 'model' | 'role';
export type Row = [label: string, value: number];

export interface Week { w: string; v: number }
export interface Run {
  id: string; title: string; day: string; builders: number; own: number; kids: number; total: number;
}
export interface Compact { id: string; chatId: string; at: string; day: string; tokens: number; title: string; source: string }
export interface Version extends SkillVersion { runs: Run[]; avg: number | null }
/** A fact card: a big value and a short label. `tone`: win = going well, warn = watch out, tip = neutral. */
export interface Tip { tone: 'warn' | 'win' | 'tip'; big: string; say: string }
/** Every tab shows exactly 3 fact cards and one short line. */
export interface TipSet { tips: Tip[]; say: string }
export type TipKey = 'spending' | 'runs' | 'size';
export interface TopChat { id: string; title: string; day: string; v: number }
/** `future`: after today; `before`: before the first chat (neither counts as a day off). */
export interface Day { d: string; v: number; future: boolean; before: boolean }

export interface Model {
  total: number;
  first: string | null;  // SAST day of the first chat
  weeks: Week[];
  today: string;
  byDay: Record<string, number>; // SAST day → value of the chats started that day
  splits: Record<Split, Row[]>;
  topChats: TopChat[];
  runCount: number;
  runs: Run[];        // biggest first
  runMed: number;
  versions: Version[];
  compacts: Compact[]; // in time order
  mid: number;
  sizeRange: [number, number];
  reports: Report[];  // weekly reports (#7), newest first
  reportsFailed: boolean;
  tips: Record<TipKey, TipSet>;
}

export const SOURCE_NAME: Record<string, string> = {
  laptop: 'Laptop',
  'cloud-default': 'Cloud · default',
  'cloud-work': 'Cloud · work',
  'cloud-side': 'Cloud · side',
};
export const sourceName = (s: string): string => SOURCE_NAME[s] ?? s;
const ROLE: Record<string, string> = { orchestrator: 'Orchestrator', builder: 'Builder', other: 'Other' };

/** Untitled chats are named by where they ran. */
export const chatLabel = (title: string | null | undefined, source: string): string =>
  title && title.trim() ? title : `Untitled ${source === 'laptop' ? 'laptop' : 'cloud'} chat`;

/** "you/Claude-Usage-Dashboard" → "claude-usage-dashboard"; none → "No repo recorded". */
export const repoName = (repo: string | null): string => {
  const last = (repo ?? '').trim().replace(/\/+$/, '').split('/').pop()?.toLowerCase().replace(/\.git$/, '');
  return last ? last : 'No repo recorded';
};

/** "claude-opus-5-5" → "Opus 5.5"; any mlx model → "local models". */
export const modelName = (m: string | null): string => {
  if (!m) return 'unknown';
  if (m.toLowerCase().includes('mlx')) return 'local models';
  if (!m.startsWith('claude-')) return m;
  return m.replace('claude-', '').replace(/-(\d+)-(\d+)$/, ' $1.$2').replace(/-(\d+)$/, ' $1').replace(/^./, (c) => c.toUpperCase());
};

export const median = (xs: number[]): number => {
  if (!xs.length) return 0;
  const s = [...xs].sort((a, b) => a - b), m = s.length >> 1;
  return s.length % 2 ? s[m]! : (s[m - 1]! + s[m]!) / 2;
};

const sumBy = <T>(xs: T[], key: (x: T) => string, val: (x: T) => number): Row[] => {
  const m = new Map<string, number>();
  for (const x of xs) m.set(key(x), (m.get(key(x)) ?? 0) + val(x));
  return [...m.entries()].sort((a, b) => b[1] - a[1]);
};

/** Every week from the first chat's week up to the week holding `today`, empty weeks included. */
export function buildWeeks(chats: ChatRow[], today: string): Week[] {
  if (!chats.length) return [];
  const first = chats.reduce((a, c) => (c.week_sast < a ? c.week_sast : a), chats[0]!.week_sast);
  const lastMonday = mondayOf(today);
  const end = lastMonday > first ? lastMonday : first;
  const byW = new Map<string, Week>();
  for (let w = first; w <= end; w = addDays(w, 7)) byW.set(w, { w, v: 0 });
  for (const c of chats) {
    const wk = byW.get(c.week_sast);
    if (!wk) continue;
    wk.v += c.cost_usd;
  }
  return [...byW.values()];
}

/** Which version window a SAST date falls in. */
export const versionOf = (sastDay: string, versions: SkillVersion[] = ORCHESTRATOR_VERSIONS): number =>
  versions.findIndex((v) => (v.from == null || sastDay >= v.from) && (v.to == null || sastDay < v.to));

export function buildModel(raw: Raw, today: string): Model {
  const chats = raw.chats;
  const total = chats.reduce((a, c) => a + c.cost_usd, 0);
  const first = chats.length ? chats.reduce((a, c) => (c.day_sast < a ? c.day_sast : a), chats[0]!.day_sast) : null;
  const weeks = buildWeeks(chats, today);

  const splits: Model['splits'] = {
    repo: sumBy(chats, (c) => repoName(c.repo), (c) => c.cost_usd).slice(0, 10),
    source: sumBy(chats, (c) => sourceName(c.source), (c) => c.cost_usd),
    model: sumBy(raw.mix, (m) => modelName(m.model), (m) => m.cost_usd).filter((r) => r[1] >= 1),
    role: sumBy(chats, (c) => ROLE[c.role] ?? c.role, (c) => c.cost_usd),
  };
  const topChats: TopChat[] = [...chats].sort((a, b) => b.cost_usd - a.cost_usd).slice(0, 25)
    .map((c) => ({ id: c.chat_id, title: chatLabel(c.title, c.source), day: c.day_sast, v: c.cost_usd }));
  const byDay: Record<string, number> = {};
  for (const c of chats) byDay[c.day_sast] = (byDay[c.day_sast] ?? 0) + c.cost_usd;

  const runs: Run[] = raw.runs.map((r) => ({
    id: r.chat_id, title: chatLabel(r.title, r.source), day: r.day_sast,
    builders: r.builders, own: r.own_cost_usd, kids: r.descendants_cost_usd, total: r.total_cost_usd,
  })).sort((a, b) => b.total - a.total);
  const runMed = median(runs.map((r) => r.total));

  const versions: Version[] = ORCHESTRATOR_VERSIONS.map((v) => ({ ...v, runs: [] as Run[], avg: null as number | null }));
  for (const r of runs) { const i = versionOf(r.day); if (i >= 0) versions[i]!.runs.push(r); }
  for (const v of versions) v.avg = v.runs.length ? v.runs.reduce((a, r) => a + r.total, 0) / v.runs.length : null;

  const chatById = new Map(chats.map((c) => [c.chat_id, c]));
  const compacts: Compact[] = raw.compacts.filter((k) => k.pre_tokens != null).map((k) => {
    const c = chatById.get(k.chat_id);
    const source = c?.source ?? 'laptop';
    return { id: k.compaction_id, chatId: k.chat_id, at: k.occurred_at, day: k.day_sast, tokens: k.pre_tokens!, title: chatLabel(c?.title, source), source };
  }).sort((a, b) => (a.at < b.at ? -1 : 1));
  const sizes = compacts.map((k) => k.tokens).sort((a, b) => a - b);
  const mid = sizes.length ? sizes[sizes.length >> 1]! : 0;

  const m: Model = {
    total, first, weeks, today, byDay,
    splits, topChats, runCount: raw.runs.length, runs, runMed, versions, compacts, mid,
    sizeRange: [sizes[0] ?? 0, sizes[sizes.length - 1] ?? 0],
    reports: raw.reports ?? [],
    reportsFailed: raw.reportsFailed ?? false,
    tips: {} as Model['tips'],
  };
  m.tips = buildTips(m, raw);
  return m;
}

// ---------- Insights: 3 short fact cards + one line per tab. Rule-based; the Overview line is Claude's
// weekly report summary when there is one for the week shown (ui.ts). ----------

/** A day "off" = under $1 of usage (so a stray cent doesn't count as a working day). */
export const OFF = 1;
const NONE: Tip = { tone: 'tip', big: '—', say: '' };
const three = (tips: Tip[], labels: string[]): Tip[] =>
  [0, 1, 2].map((i) => tips[i] ?? { ...NONE, say: labels[i] ?? '' });
const one = (n: number): string => (n >= 10 ? String(Math.round(n)) : n.toFixed(1).replace(/\.0$/, ''));
const DAY_LONG: Record<string, string> = { Mon: 'Monday', Tue: 'Tuesday', Wed: 'Wednesday', Thu: 'Thursday', Fri: 'Friday', Sat: 'Saturday', Sun: 'Sunday' };

/** The 7 days (Mon–Sun) of week `i`, with their value; days after today are `future`. */
export function weekDays(m: Model, i: number): Day[] {
  const w = m.weeks[i];
  if (!w) return [];
  return [0, 1, 2, 3, 4, 5, 6].map((k) => {
    const d = addDays(w.w, k);
    return { d, v: m.byDay[d] ?? 0, future: d > m.today, before: m.first != null && d < m.first };
  });
}

/** Days in a row with usage, ending today (or yesterday, if today has none yet). */
export function streak(m: Model): number {
  let d = (m.byDay[m.today] ?? 0) >= OFF ? m.today : addDays(m.today, -1), n = 0;
  while ((m.byDay[d] ?? 0) >= OFF && n < 3660) { n++; d = addDays(d, -1); }
  return n;
}

/** "Last week", "This week", or "Week of 7 Sep". */
export function weekName(m: Model, i: number): string {
  const L = m.weeks.length;
  if (i === L - 1) return 'This week';
  if (i === L - 2) return 'Last week';
  return `Week of ${day(m.weeks[i]?.w ?? m.today)}`;
}

/** The short line under the week's big number. */
export function weekLine(m: Model, i: number): string {
  const tot = m.weeks[i]?.v ?? 0, prev = m.weeks[i - 1]?.v ?? 0, cur = i === m.weeks.length - 1;
  if (tot < 0.005) return cur ? 'Nothing yet. Fresh week.' : 'No usage this week.';
  if (prev > 5) return `${(tot / prev).toFixed(1)}× the week before`;
  if (i === 0) return cur ? 'Your first week so far' : 'Your first recorded week';
  return cur ? 'This week so far' : 'The week before was quiet';
}

/** Overview's fact cards and line, for the week shown. */
export function weekTips(m: Model, i: number): TipSet {
  const labels = ['Days off', 'Biggest day', 'Streak'];
  const w = m.weeks[i];
  if (!w) return { tips: three([], labels), say: 'No chats recorded yet.' };
  const cur = i === m.weeks.length - 1, prevW = m.weeks[i - 1], prev = prevW?.v ?? 0;
  const s = streak(m);
  const st: Tip = s ? { tone: 'win', big: plural(s, 'day'), say: 'Streak' } : { tone: 'tip', big: 'Paused', say: 'Streak' };
  if (cur && w.v < 0.005) {
    const lastDays = weekDays(m, i - 1).filter((d) => !d.before), off = lastDays.filter((d) => d.v < OFF).length;
    const tips: Tip[] = prevW
      ? [{ tone: 'tip', big: usd(prev, 0), say: 'Last week' }, { tone: off ? 'win' : 'warn', big: `${off} of ${lastDays.length}`, say: 'Days off last week' }, st]
      : [{ ...NONE, say: 'Last week' }, { ...NONE, say: 'Days off last week' }, st];
    return { tips, say: 'Fresh week. Nothing spent yet.' };
  }
  const days = weekDays(m, i).filter((d) => !d.future && !d.before);
  const off = days.filter((d) => d.v < OFF).length;
  const big = days.reduce((a, d) => (d.v > a.v ? d : a), days[0] ?? { d: w.w, v: 0, future: false, before: false });
  const first: Tip = cur
    ? { tone: 'tip', big: `${days.length} of 7`, say: 'Days so far' }
    : { tone: off ? 'win' : 'warn', big: `${off} of ${days.length}`, say: 'Days off' };
  const bigTip: Tip = big.v >= 0.005 ? { tone: 'tip', big: `${dow(big.d)} ${usd(big.v, 0)}`, say: 'Biggest day' } : { ...NONE, say: 'Biggest day' };
  let say: string;
  if (w.v < 0.005) say = 'No usage this week.';
  else if (prev >= 5 && big.v > prev) say = `${DAY_LONG[dow(big.d)]} alone cost more than the whole week before.`;
  else if (prev >= 5 && w.v > prev * 1.2) say = `Pricier than the week before. ${DAY_LONG[dow(big.d)]} was the peak.`;
  else if (prev >= 5 && w.v < prev * 0.8) say = 'Lighter than the week before.';
  else if (prev >= 5) say = 'About the same as the week before.';
  else say = `${DAY_LONG[dow(big.d)]} was the busiest day.`;
  return { tips: [first, bigTip, st], say };
}

export function buildTips(m: Model, raw: Raw): Record<TipKey, TipSet> {
  // Spending
  const untagged = m.splits.repo.find((r) => r[0] === 'No repo recorded')?.[1] ?? 0;
  const mixTotal = raw.mix.reduce((a, r) => a + r.cost_usd, 0);
  const topModel = m.splits.model[0];
  const top5 = m.topChats.slice(0, 5).reduce((a, c) => a + c.v, 0);
  const top = m.topChats[0];
  const spending: TipSet = {
    tips: m.total > 0 ? [
      { tone: pct(untagged, m.total) >= 10 ? 'warn' : 'win', big: `${pct(untagged, m.total)}%`, say: 'Untagged (no repo)' },
      topModel ? { tone: 'tip', big: `${pct(topModel[1], mixTotal)}%`, say: `On ${topModel[0]}` } : { ...NONE, say: 'Top model' },
      { tone: 'tip', big: `${pct(top5, m.total)}%`, say: 'Top 5 chats' },
    ] : three([], ['Untagged (no repo)', 'Top model', 'Top 5 chats']),
    say: top ? `Your priciest chat, on ${day(top.day)}, cost ${usd(top.v, 0)}: ${pct(top.v, m.total)}% of everything.` : 'No chats recorded yet.',
  };

  // Chats (orchestrator chats and skill versions)
  const known = raw.rule[0]?.orchestrators_known ?? 0;
  const passed = raw.rule.filter((r) => r.passed_40).length;
  const avgB = (rs: Run[]) => (rs.length ? rs.reduce((a, r) => a + r.builders, 0) / rs.length : null);
  const before = m.versions[0], latest = [...m.versions].reverse().find((v) => v !== before && v.runs.length);
  const b0 = before ? avgB(before.runs) : null, b1 = latest ? avgB(latest.runs) : null, bAll = avgB(m.runs);
  const runTips: Tip[] = [
    m.runs.length ? { tone: 'win', big: usd(m.runMed, 0), say: 'Typical chat' } : { ...NONE, say: 'Typical chat' },
    b0 != null && b1 != null ? { tone: b1 <= b0 ? 'win' : 'warn', big: `${one(b0)} → ${one(b1)}`, say: 'Builders per chat' }
      : bAll != null ? { tone: 'tip', big: one(bAll), say: 'Builders per chat' } : { ...NONE, say: 'Builders per chat' },
    known ? { tone: passed ? 'warn' : 'win', big: `${passed} of ${known}`, say: 'Passed 40 prompts' } : { ...NONE, say: 'Passed 40 prompts' },
  ];
  const bigRun = m.runs[0];
  const runSay = known && passed ? `${plural(passed, 'orchestrator chat')} passed 40 prompts. Hand off sooner.`
    : known ? 'Short orchestrators are working. None passed 40 prompts.'
      : bigRun && m.runMed > 0 && bigRun.total >= m.runMed * 2 ? `The biggest one cost ${Math.round(bigRun.total / m.runMed)}× a typical one.`
        : m.runs.length ? 'Orchestrator chats cost about the same each.' : 'No orchestrator chats yet.';

  // Size
  const n = m.compacts.length, mid = m.mid, monday = mondayOf(m.today);
  const size: TipSet = {
    tips: n ? [
      { tone: 'warn', big: `${m.compacts.filter((c) => c.tokens >= mid).length} of ${n}`, say: `Passed ${tok(mid)}` },
      { tone: 'warn', big: tok(m.sizeRange[1]), say: 'Biggest' },
      { tone: 'tip', big: String(m.compacts.filter((c) => c.day >= monday).length), say: 'Compacts this week' },
    ] : three([], ['Passed the middle', 'Biggest', 'Compacts this week']),
    say: n ? `Start a fresh chat around ${tok(Math.max(50000, Math.floor((mid * 0.85) / 50000) * 50000))} to skip a compact.` : 'No auto-compacts recorded yet.',
  };

  return { spending, runs: { tips: runTips, say: runSay }, size };
}
