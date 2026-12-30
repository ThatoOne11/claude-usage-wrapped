import { describe, expect, it } from 'vitest';
import type { Report } from './data';
import { reportDetails, reportFor, tabSay, weekRange } from './report';

const rep = (o: Partial<Report> = {}): Report => ({
  week_start: '2026-11-30',
  summary: 'Last week: 12 chats, $40.',
  sections: [{ title: 'What changed', body: 'Cost went up.' }],
  suggestions: [
    { skill: 'orchestrator', change: 'Hand off at 30 prompts.', why: '3 chats passed 40.', status: 'proposed', proposal: 'c-1' },
    { skill: 'worker-rules', change: 'Use targeted checks only.', why: 'Full checks cost $6.', status: 'not_raised' },
  ],
  chats_covered: 12,
  cost_covered: 40.4,
  updated_at: '2026-12-07T05:03:00Z',
  tab_lines: {},
  ...o,
});

describe('weekly report', () => {
  it('finds the report about the week shown, or none', () => {
    const list = [rep(), rep({ week_start: '2026-11-23', summary: 'Older.' })];
    expect(reportFor(list, '2026-11-23')?.summary).toBe('Older.');
    expect(reportFor(list, '2026-11-16')).toBeUndefined();
    expect(reportFor(list, undefined)).toBeUndefined();
  });

  it('folds the sections and suggested skill changes under "Read the full report"', () => {
    const h = reportDetails(rep());
    expect(h).toContain('<summary>Read the full report</summary>');
    expect(h).toContain('30 Nov – 6 Dec · 12 chats · $40');
    expect(h).toContain('<h3>What changed</h3><p>Cost went up.</p>');
    expect(h).toContain('Orchestrator skill:</b> Hand off at 30 prompts.');
    expect(h).toContain('Saved as a proposal');
    expect(h).toContain('Worker rules skill:</b> Use targeted checks only.');
    expect(h).toContain('Not saved as a proposal');
    expect(h).toContain('on 7 Dec');
    expect(h).not.toContain(rep().summary); // the summary is the "Claude says" line, not repeated here
  });

  it('has nothing to fold when the report is only a summary', () => {
    expect(reportDetails(rep({ sections: [], suggestions: [] }))).toBe('');
    expect(reportDetails(rep({ suggestions: [] }))).not.toContain('Suggested skill changes');
  });

  it('escapes everything that came from the database', () => {
    const h = reportDetails(rep({ sections: [{ title: '<b>', body: '"&<img src=x onerror=alert(1)>' }] }));
    expect(h).not.toContain('<img');
    expect(h).toContain('<h3>&lt;b&gt;</h3><p>&quot;&amp;&lt;img src=x onerror=alert(1)&gt;</p>');
  });

  it('week range crosses months', () => {
    expect(weekRange('2026-11-30')).toBe('30 Nov – 6 Dec');
  });
});

describe('"Claude says" on Spending, Chats and Size (#19)', () => {
  const lines = { spending: 'Spending: $40, up from $30.', chats: '3 orchestrator chats.' };
  const TODAY = '2026-12-09'; // Wednesday: this week is 7 Dec, last week 30 Nov
  const list = [rep({ tab_lines: lines }), rep({ week_start: '2026-11-23', tab_lines: { size: 'Older.' } })];

  it('uses the newest report\'s line for that tab when it is about last week or this week', () => {
    expect(tabSay(list, 'spending', 'rule', TODAY)).toBe('Spending: $40, up from $30.');
    expect(tabSay(list, 'chats', 'rule', TODAY)).toBe('3 orchestrator chats.');
    expect(tabSay([rep({ week_start: '2026-12-07', tab_lines: lines })], 'chats', 'rule', TODAY), 'this week').toBe('3 orchestrator chats.');
    expect(tabSay(list, 'spending', 'rule', '2026-12-13'), 'Sunday: still last week').toBe('Spending: $40, up from $30.');
  });

  it('a stale newest report (older than last week) gives the rule-based line', () => {
    expect(tabSay(list, 'spending', 'rule', '2026-12-14'), 'next Monday: 30 Nov is two weeks back').toBe('rule');
    expect(tabSay(list, 'chats', 'rule', '2026-12-21')).toBe('rule');
  });

  it('falls back to the rule-based line when the tab has no line, there is no report, or the report predates #19', () => {
    expect(tabSay(list, 'size', 'rule', TODAY), 'an older report\'s line is not used').toBe('rule');
    expect(tabSay([], 'spending', 'rule', TODAY)).toBe('rule');
    expect(tabSay([rep()], 'chats', 'rule', TODAY)).toBe('rule');
    expect(tabSay([{ ...rep(), tab_lines: undefined } as unknown as Report], 'size', 'rule', TODAY)).toBe('rule');
  });
});
