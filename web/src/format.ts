// Formatting helpers. Every value from the database goes through esc() before it joins HTML.

export const TZ = 'Africa/Johannesburg';

export const esc = (s: unknown): string =>
  String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c] ?? c);

export const usd = (v: number, dp?: number): string => {
  const n = Number.isFinite(v) ? v : 0;
  const d = dp ?? (Math.abs(n) >= 100 ? 0 : 2);
  const s = Math.abs(n).toLocaleString('en-US', { minimumFractionDigits: d, maximumFractionDigits: d });
  return (n < 0 && s.replace(/[0.,]/g, '') !== '' ? '-$' : '$') + s;
};

export const tok = (v: number): string => {
  const n = Number.isFinite(v) ? v : 0;
  if (n >= 1e9) return (n / 1e9).toFixed(1) + 'B';
  if (n >= 1e6) return (n / 1e6).toFixed(1) + 'M';
  if (n >= 1e3) return Math.round(n / 1e3) + 'K';
  return String(Math.round(n));
};

const MON = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];

/** "2026-12-06" → "6 Dec". */
export const day = (isoDate: string): string => {
  const [, m, d] = isoDate.slice(0, 10).split('-').map(Number);
  return `${d} ${MON[(m ?? 1) - 1]}`;
};

const sastFmt = new Intl.DateTimeFormat('en-CA', { timeZone: TZ, year: 'numeric', month: '2-digit', day: '2-digit' });

/** The SAST calendar date (YYYY-MM-DD) of an instant. */
export const sastDate = (at: string | Date): string => sastFmt.format(typeof at === 'string' ? new Date(at) : at);

/** Monday (YYYY-MM-DD) of the week holding a YYYY-MM-DD date. */
export const mondayOf = (isoDate: string): string => {
  const d = new Date(isoDate.slice(0, 10) + 'T00:00:00Z');
  const back = (d.getUTCDay() + 6) % 7;
  d.setUTCDate(d.getUTCDate() - back);
  return d.toISOString().slice(0, 10);
};

export const addDays = (isoDate: string, n: number): string => {
  const d = new Date(isoDate.slice(0, 10) + 'T00:00:00Z');
  d.setUTCDate(d.getUTCDate() + n);
  return d.toISOString().slice(0, 10);
};

const DOW = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];

/** "2026-12-06" → "Sun". */
export const dow = (isoDate: string): string => DOW[new Date(isoDate.slice(0, 10) + 'T00:00:00Z').getUTCDay()]!;

export const plural = (k: number, w: string): string => `${k} ${w}${k === 1 ? '' : 's'}`;
export const pct = (a: number, b: number): number => (b ? Math.round((a / b) * 100) : 0);
