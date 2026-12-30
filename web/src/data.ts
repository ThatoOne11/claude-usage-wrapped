// Reads the metric views (0008, 0010, 0011) and the weekly reports (0012) once, on page open. No live updates.
import type { SupabaseClient } from '@supabase/supabase-js';

export interface ChatRow {
  chat_id: string;
  title: string | null;
  source: string;
  role: 'orchestrator' | 'builder' | 'other';
  parent_chat_id: string | null;
  started_at: string;
  day_sast: string;
  week_sast: string;
  cost_usd: number;
  user_turns: number;
  repo: string | null;
}

export interface RunRow {
  chat_id: string;
  title: string | null;
  source: string;
  started_at: string;
  day_sast: string;
  wall_seconds: number;
  builders: number;
  own_cost_usd: number;
  descendants_cost_usd: number;
  total_cost_usd: number;
}

export interface TicketRow { ticket_number: number; cost_usd: number }
export interface MixRow { model: string | null; cost_usd: number }
export interface CompactRow {
  compaction_id: string;
  chat_id: string;
  occurred_at: string;
  day_sast: string;
  pre_tokens: number | null;
}
export interface RuleRow { prompts_before: number | null; passed_40: boolean | null; orchestrators_known: number }
export interface SizePoint { at: string; context_tokens: number }

export interface Section { title: string; body: string }
export interface Suggestion {
  skill: string;
  change: string;
  why: string;
  status: 'proposed' | 'not_raised';
  proposal?: string | null;
}
/** Claude's one-line note per tab; keys match the insights function's `tab_lines`. */
export type TabLineKey = 'spending' | 'chats' | 'size';
export type TabLines = Partial<Record<TabLineKey, string>>;
export const TAB_LINE_KEYS: readonly TabLineKey[] = ['spending', 'chats', 'size'];

export interface Report {
  week_start: string;
  summary: string;
  sections: Section[];
  suggestions: Suggestion[];
  chats_covered: number;
  cost_covered: number;
  updated_at: string;
  tab_lines: TabLines;      // {} for reports written before #19
}

export interface Raw {
  reports: Report[];        // newest week first; empty before the first report
  reportsFailed?: boolean;  // the reports couldn't be read (not just "none yet")
  chats: ChatRow[];
  runs: RunRow[];
  tickets: TicketRow[];
  mix: MixRow[];
  compacts: CompactRow[];
  rule: RuleRow[];
}

const PAGE = 1000; // PostgREST's max_rows

async function all<T>(db: SupabaseClient, view: string, cols: string, order: string[]): Promise<T[]> {
  const out: T[] = [];
  for (let from = 0; ; from += PAGE) {
    let q = db.from(view).select(cols);
    for (const o of order) q = q.order(o); // a unique order, so pages don't overlap
    const { data, error } = await q.range(from, from + PAGE - 1);
    if (error) throw new Error(`${view}: ${error.message}`);
    const rows = (data ?? []) as T[];
    out.push(...rows);
    if (rows.length < PAGE) return out;
  }
}

const n = (v: unknown): number => Number(v ?? 0) || 0;

export const REPORT_WEEKS = 12;

export interface Reports { reports: Report[]; failed: boolean }

// PostgREST's "table not in the schema cache" and Postgres' "undefined table":
// 0012 isn't pushed yet, so there is simply no report.
const MISSING_TABLE = new Set(['PGRST205', '42P01']);
// Postgres' "undefined column" (PostgREST passes it on) and PostgREST's own "column not found":
// 0012 is pushed but 0013 (tab_lines, #19) isn't yet.
const MISSING_COLUMN = new Set(['42703', 'PGRST204']);
const REPORT_COLS = 'week_start,summary,sections,suggestions,chats_covered,cost_covered,updated_at';

/** Only the known tabs' non-blank lines; anything else (null, an older row, a bad value) is dropped. */
function tabLines(v: unknown): TabLines {
  const out: TabLines = {};
  if (!v || typeof v !== 'object' || Array.isArray(v)) return out;
  for (const k of TAB_LINE_KEYS) {
    const line = (v as Record<string, unknown>)[k];
    if (typeof line === 'string' && line.trim()) out[k] = line;
  }
  return out;
}

/**
 * The newest weekly reports. Never fails the page: a missing table (0012
 * not pushed yet) is the empty state; any other error sets `failed`, so the
 * card says it couldn't load the report while the rest of the page still loads.
 */
export async function loadReports(db: SupabaseClient): Promise<Reports> {
  try {
    const read = (cols: string) => db.from('insights_reports').select(cols)
      .order('week_start', { ascending: false }).limit(REPORT_WEEKS);
    let { data, error } = await read(`${REPORT_COLS},tab_lines`);
    // 0013 not pushed yet: read the reports without their tab lines.
    if (error && MISSING_COLUMN.has(error.code ?? '')) ({ data, error } = await read(REPORT_COLS));
    if (error) return { reports: [], failed: !MISSING_TABLE.has(error.code ?? '') };
    const rows = Array.isArray(data) ? (data as unknown as Report[]) : [];
    return {
      failed: false,
      reports: rows.map((r) => ({
        ...r,
        sections: Array.isArray(r.sections) ? r.sections : [],
        suggestions: Array.isArray(r.suggestions) ? r.suggestions : [],
        chats_covered: n(r.chats_covered),
        cost_covered: n(r.cost_covered),
        tab_lines: tabLines(r.tab_lines),
      })),
    };
  } catch {
    return { reports: [], failed: true };
  }
}

export async function loadAll(db: SupabaseClient): Promise<Raw> {
  const [rep, chats, runs, tickets, mix, compacts, rule] = await Promise.all([
    loadReports(db),
    all<ChatRow>(db, 'v_chat_cost',
      'chat_id,title,source,role,parent_chat_id,started_at,day_sast,week_sast,cost_usd,user_turns,repo', ['chat_id']),
    all<RunRow>(db, 'v_orchestrator_run',
      'chat_id,title,source,started_at,day_sast,wall_seconds,builders,own_cost_usd,descendants_cost_usd,total_cost_usd', ['chat_id']),
    all<TicketRow>(db, 'v_ticket_cost', 'ticket_number,cost_usd', ['ticket_number']),
    all<MixRow>(db, 'v_model_mix', 'week_sast,model,role,cost_usd', ['week_sast', 'model', 'role']),
    all<CompactRow>(db, 'v_compaction_size', 'compaction_id,chat_id,occurred_at,day_sast,pre_tokens', ['compaction_id']),
    all<RuleRow>(db, 'v_orchestrator_prompt_rule', 'chat_id,prompts_before,passed_40,orchestrators_known', ['chat_id']),
  ]);
  return {
    reports: rep.reports,
    reportsFailed: rep.failed,
    chats: chats.map((c) => ({ ...c, cost_usd: n(c.cost_usd), user_turns: n(c.user_turns) })),
    runs: runs.map((r) => ({
      ...r, wall_seconds: n(r.wall_seconds), builders: n(r.builders), own_cost_usd: n(r.own_cost_usd),
      descendants_cost_usd: n(r.descendants_cost_usd), total_cost_usd: n(r.total_cost_usd),
    })),
    tickets: tickets.map((t) => ({ ticket_number: n(t.ticket_number), cost_usd: n(t.cost_usd) })),
    mix: mix.map((m) => ({ model: m.model, cost_usd: n(m.cost_usd) })),
    compacts: compacts.map((k) => ({ ...k, pre_tokens: k.pre_tokens == null ? null : n(k.pre_tokens) })),
    rule: rule.map((r) => ({ ...r, prompts_before: r.prompts_before == null ? null : n(r.prompts_before), orchestrators_known: n(r.orchestrators_known) })),
  };
}

/** One chat's context size over time (Size tab), loaded when its row is tapped. */
export async function loadSeries(db: SupabaseClient, chatId: string): Promise<SizePoint[]> {
  const out: SizePoint[] = [];
  for (let from = 0; ; from += PAGE) {
    const { data, error } = await db.from('v_chat_size_series').select('at,context_tokens')
      .eq('chat_id', chatId).order('at').order('turn_index').range(from, from + PAGE - 1);
    if (error) throw new Error(`v_chat_size_series: ${error.message}`);
    const rows = (data ?? []) as SizePoint[];
    out.push(...rows.map((p) => ({ at: p.at, context_tokens: n(p.context_tokens) })));
    if (rows.length < PAGE) return out;
  }
}
