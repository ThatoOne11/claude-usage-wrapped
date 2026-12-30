import type { SupabaseClient } from '@supabase/supabase-js';
import { describe, expect, it } from 'vitest';
import { loadReports } from './data';

type Result = { data?: unknown; error?: { code?: string; message: string } | null } | 'throw';
// A fake client whose insights_reports query resolves to `result` (or throws). With `withoutTabLines`,
// a select that names tab_lines gets that result instead (0013 not pushed). `selects` records each select.
const db = (result: Result, withoutTabLines?: Result) => {
  const selects: string[] = [];
  let cols = '';
  const q = {
    select: (c: string) => { cols = c; selects.push(c); return q; }, order: () => q,
    limit: () => {
      const r = withoutTabLines && cols.includes('tab_lines') ? withoutTabLines : result;
      return r === 'throw' ? Promise.reject(new Error('network')) : Promise.resolve({ data: null, error: null, ...r });
    },
  };
  return Object.assign({ from: () => q } as unknown as SupabaseClient, { selects });
};

describe('loadReports', () => {
  it('a missing table (0012 not pushed) is the empty state, not an error', async () => {
    expect(await loadReports(db({ error: { code: 'PGRST205', message: 'not in schema cache' } }))).toEqual({ reports: [], failed: false });
    expect(await loadReports(db({ error: { code: '42P01', message: 'undefined table' } }))).toEqual({ reports: [], failed: false });
  });

  it('any other error, or a network failure, is "couldn\'t load"', async () => {
    expect(await loadReports(db({ error: { code: '42501', message: 'permission denied' } }))).toEqual({ reports: [], failed: true });
    expect(await loadReports(db({ error: { message: 'no code' } }))).toEqual({ reports: [], failed: true });
    expect(await loadReports(db('throw'))).toEqual({ reports: [], failed: true });
  });

  it('rows come back with numbers as numbers and arrays as arrays', async () => {
    const row = { week_start: '2026-11-30', summary: 's', sections: null, suggestions: [], chats_covered: '3', cost_covered: '4.5', updated_at: 'x' };
    expect(await loadReports(db({ data: [row] }))).toEqual({
      failed: false, reports: [{ ...row, sections: [], chats_covered: 3, cost_covered: 4.5, tab_lines: {} }],
    });
  });
});

describe('loadReports: tab_lines (#19)', () => {
  const row = { week_start: '2026-11-30', summary: 's', sections: [], suggestions: [], chats_covered: 3, cost_covered: 4, updated_at: 'x' };

  it('reads tab_lines and keeps only the known tabs\' non-blank lines', async () => {
    const tab_lines = { spending: 'S', chats: '  ', size: 7, overview: 'no' };
    const out = await loadReports(db({ data: [{ ...row, tab_lines }] }));
    expect(out.reports[0]!.tab_lines).toEqual({ spending: 'S' });
  });

  it('null, an array or a missing tab_lines reads as {}', async () => {
    for (const tab_lines of [null, ['S'], undefined, 'S']) {
      expect((await loadReports(db({ data: [{ ...row, tab_lines }] }))).reports[0]!.tab_lines).toEqual({});
    }
  });

  it('0012 pushed but not 0013: reads the reports again without tab_lines, not "couldn\'t load"', async () => {
    for (const code of ['42703', 'PGRST204']) {
      const fake = db({ data: [row] }, { error: { code, message: 'column insights_reports.tab_lines does not exist' } });
      expect(await loadReports(fake)).toEqual({ failed: false, reports: [{ ...row, tab_lines: {} }] });
      expect(fake.selects).toHaveLength(2);
      expect(fake.selects[0]).toContain('tab_lines');
      expect(fake.selects[1]).not.toContain('tab_lines');
    }
  });

  it('any other error on the first read is still "couldn\'t load", with no second read', async () => {
    const fake = db({ error: { code: '42501', message: 'permission denied' } });
    expect(await loadReports(fake)).toEqual({ reports: [], failed: true });
    expect(fake.selects).toHaveLength(1);
  });
});
