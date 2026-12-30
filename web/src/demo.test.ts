import { describe, expect, it } from 'vitest';
import { DEMO_TODAY, demoRaw, demoSeries } from './demo';
import { buildModel } from './model';

describe('demo data', () => {
  const raw = demoRaw(), m = buildModel(raw, DEMO_TODAY);

  it('fills every tab', () => {
    expect(m.weeks.length).toBeGreaterThan(10);
    expect(m.runs.length).toBeGreaterThan(5);
    expect(m.compacts.length).toBeGreaterThan(5);
    expect(m.versions.every((v) => v.avg != null)).toBe(true);
  });

  it('adds up: each orchestrator chat plus its builders is its run total', () => {
    for (const r of raw.runs) {
      const own = raw.chats.find((c) => c.chat_id === r.chat_id)!.cost_usd;
      const kids = raw.chats.filter((c) => c.parent_chat_id === r.chat_id).reduce((a, c) => a + c.cost_usd, 0);
      expect(r.total_cost_usd).toBeCloseTo(own + kids, 2);
    }
    expect(raw.mix.reduce((a, x) => a + x.cost_usd, 0)).toBeCloseTo(m.total, 1);
  });

  it('has a size series for every compact, and nothing after today', async () => {
    for (const c of m.compacts) expect((await demoSeries(c.chatId)).length).toBeGreaterThan(5);
    expect(raw.chats.every((c) => c.day_sast <= DEMO_TODAY)).toBe(true);
  });
});
