// Claude's weekly report on the Overview: its summary is the tab's "Claude says" line for the week
// it covers, and the rest (sections, suggested skill changes) folds away under "Read the full report".
// Pure HTML from data, so it can be unit tested; every value goes through esc().
import type { Report, TabLineKey } from './data';
import { addDays, day, esc, mondayOf, plural, sastDate, usd } from './format';

const SKILL: Record<string, string> = { orchestrator: 'Orchestrator skill', 'worker-rules': 'Worker rules skill' };

/** "30 Nov – 6 Dec". */
export const weekRange = (monday: string): string => `${day(monday)} – ${day(addDays(monday, 6))}`;

/** The report about the week starting `monday`, if Claude wrote one. */
export const reportFor = (reports: Report[], monday: string | undefined): Report | undefined =>
  monday ? reports.find((r) => r.week_start === monday) : undefined;

/**
 * The "Claude says" line for Spending, Chats or Size: the newest report's line for that tab
 * when Claude wrote one and that report is about last week or this week (SAST, from `today`);
 * else the rule-based line, so a stale line never stands in for current numbers.
 * `reports` is newest week first; `today` is a SAST YYYY-MM-DD.
 */
export function tabSay(reports: Report[], tab: TabLineKey, fallback: string, today: string): string {
  const r = reports[0], monday = mondayOf(today);
  if (!r || (r.week_start !== monday && r.week_start !== addDays(monday, -7))) return fallback;
  return r.tab_lines?.[tab] ?? fallback;
}

function suggestion(s: Report['suggestions'][number]): string {
  const where = s.status === 'proposed' ? 'Saved as a proposal.' : 'Not saved as a proposal.';
  return `<li><b>${esc(SKILL[s.skill] ?? s.skill)}:</b> ${esc(s.change)} <span class="st">${where}</span></li>`;
}

/** The folded rest of a report (empty when it has nothing beyond the summary). */
export function reportDetails(r: Report): string {
  if (!r.sections.length && !r.suggestions.length) return '';
  return `<details class="rep" id="rep"><summary>Read the full report</summary>
    <p class="mute">${esc(weekRange(r.week_start))} · ${plural(r.chats_covered, 'chat')} · ${esc(usd(r.cost_covered, 0))}</p>
    ${r.sections.map((s) => `<h3>${esc(s.title)}</h3><p>${esc(s.body)}</p>`).join('')}
    ${r.suggestions.length ? `<h3>Suggested skill changes</h3><ul class="sugg">${r.suggestions.map(suggestion).join('')}</ul>` : ''}
    <p class="mute">Written by Claude on ${esc(day(sastDate(r.updated_at)))}.</p></details>`;
}
