// Weekly report validation. Returns a
// reason for a 400, or null. Reasons name the field, never its value.

type Obj = Record<string, unknown>;
const isObj = (v: unknown): v is Obj => v !== null && typeof v === "object" && !Array.isArray(v);

export const SKILLS = ["orchestrator", "worker-rules"] as const;
export const LIMITS = {
  summary: 2000, sections: 8, sectionTitle: 80, sectionBody: 2000,
  suggestions: 3, change: 800, why: 600, proposal: 200, model: 100, tabLine: 160,
} as const;
const REPORT_KEYS = [
  "week_start", "summary", "sections", "suggestions", "model", "chats_covered", "cost_covered", "tab_lines",
];
/** One optional "Claude says" line per dashboard tab. */
export const TAB_LINE_KEYS = ["spending", "chats", "size"] as const;
const SECTION_KEYS = ["title", "body"];
const SUGGESTION_KEYS = ["skill", "change", "why", "status", "proposal"];
const STATUSES = ["proposed", "not_raised"];

/** The SAST date (YYYY-MM-DD) of an instant. SAST is UTC+2 all year. */
export function sastDate(now: Date): string {
  return new Date(now.getTime() + 2 * 3600_000).toISOString().slice(0, 10);
}

const addDays = (iso: string, n: number) =>
  new Date(Date.parse(iso + "T00:00:00Z") + n * 86400_000).toISOString().slice(0, 10);

/** Monday of the SAST week holding `now`. */
export function thisMonday(now: Date): string {
  const d = sastDate(now);
  const dow = new Date(d + "T00:00:00Z").getUTCDay(); // 0 = Sunday
  return addDays(d, -((dow + 6) % 7));
}

/** Monday of the last full SAST week before `now` (what a Monday 07:00 run reports on). */
export const lastWeek = (now: Date) => addDays(thisMonday(now), -7);

/** A YYYY-MM-DD Monday from 2026-01-05 up to this week's Monday; else a reason. */
export function checkWeek(v: unknown, now: Date): string | null {
  if (typeof v !== "string" || !/^\d{4}-\d{2}-\d{2}$/.test(v)) return "week must be YYYY-MM-DD";
  const t = Date.parse(v + "T00:00:00Z");
  if (Number.isNaN(t) || new Date(t).toISOString().slice(0, 10) !== v) return "week must be a real date";
  if (new Date(t).getUTCDay() !== 1) return "week must be a Monday";
  if (v < "2026-01-05" || v > thisMonday(now)) return "week out of range";
  return null;
}

// Well-formed only: a lone UTF-16 surrogate (e.g. JSON "\ud800") can't be stored as text.
const text = (v: unknown, max: number, optional = false): boolean =>
  (optional && (v === undefined || v === null)) ||
  (typeof v === "string" && v.trim().length > 0 && v.length <= max && !v.includes("\u0000") && v.isWellFormed());

const onlyKeys = (o: Obj, keys: string[]) => Object.keys(o).every((k) => keys.includes(k));

export const NOT_RECENT = "week_start must be last week or this week (add ?redo=1 to redo an older week)";

/**
 * `redo` (POST ?redo=1) lets a report for an older week be written or replaced;
 * without it only last week and this week are accepted, so a stray run can't
 * overwrite history.
 */
export function validateReport(r: unknown, now: Date, redo = false): string | null {
  if (!isObj(r)) return "body must be a JSON object";
  if (!onlyKeys(r, REPORT_KEYS)) return "unknown field";
  const week = checkWeek(r.week_start, now);
  if (week) return week.replace(/^week/, "week_start");
  if (!redo && r.week_start !== lastWeek(now) && r.week_start !== thisMonday(now)) return NOT_RECENT;
  if (!text(r.summary, LIMITS.summary)) return "summary";
  if (!Array.isArray(r.sections) || r.sections.length > LIMITS.sections) return "sections";
  for (const s of r.sections) {
    if (!isObj(s) || !onlyKeys(s, SECTION_KEYS) || !text(s.title, LIMITS.sectionTitle) || !text(s.body, LIMITS.sectionBody)) {
      return "sections item";
    }
  }
  if (!Array.isArray(r.suggestions) || r.suggestions.length > LIMITS.suggestions) return "suggestions";
  for (const s of r.suggestions) {
    if (
      !isObj(s) || !onlyKeys(s, SUGGESTION_KEYS) || !(SKILLS as readonly unknown[]).includes(s.skill) ||
      !text(s.change, LIMITS.change) || !text(s.why, LIMITS.why) || !STATUSES.includes(s.status as string) ||
      !text(s.proposal, LIMITS.proposal, true)
    ) return "suggestions item";
  }
  if (!text(r.model, LIMITS.model, true)) return "model";
  if (r.tab_lines !== undefined) {
    const t = r.tab_lines;
    if (!isObj(t) || !onlyKeys(t, [...TAB_LINE_KEYS])) return "tab_lines";
    for (const k of TAB_LINE_KEYS) {
      if (t[k] !== undefined && !text(t[k], LIMITS.tabLine)) return "tab_lines";
    }
  }
  if (!Number.isInteger(r.chats_covered) || (r.chats_covered as number) < 0 || (r.chats_covered as number) > 1_000_000) {
    return "chats_covered";
  }
  if (typeof r.cost_covered !== "number" || !Number.isFinite(r.cost_covered) || r.cost_covered < 0 || r.cost_covered > 1e9) {
    return "cost_covered";
  }
  return null;
}
