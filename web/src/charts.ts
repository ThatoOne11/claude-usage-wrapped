// Hand-made SVG (no chart library): one chat's context size as it grew, with a dashed line at the
// usual auto-compact size. Drawn in a fixed 300×160 viewBox that stretches to its box.
import type { SizePoint } from './data';
import { esc, tok } from './format';

const W = 300, H = 160, TOP = 8;

/** The SVG's inner markup: the dashed middle line and the polyline (time on x, tokens on y). */
export function sizeLineSvg(series: SizePoint[], compact: { at: string; tokens: number }, mid: number): string {
  const s: [number, number][] = series.map((p) => [Date.parse(p.at), p.context_tokens]);
  s.push([Date.parse(compact.at), compact.tokens]);
  s.sort((a, b) => a[0] - b[0]);
  const t0 = s[0]![0], t1 = Math.max(s[s.length - 1]![0], t0 + 1);
  const max = Math.max(500000, mid, ...s.map((p) => p[1]));
  const x = (t: number) => (s.length < 2 ? W : ((t - t0) / (t1 - t0)) * W).toFixed(1);
  const y = (v: number) => (H - (v / max) * (H - TOP)).toFixed(1);
  const pts = (s.length < 2 ? [[t0, compact.tokens], ...s] : s).map((p, i) => `${s.length < 2 && i === 0 ? 0 : x(p[0]!)},${y(p[1]!)}`).join(' ');
  return `<title>${esc(`Grew to ${tok(compact.tokens)} before compacting`)}</title>` +
    `<line class="mid" x1="0" x2="${W}" y1="${y(mid)}" y2="${y(mid)}" vector-effect="non-scaling-stroke"/>` +
    `<polyline points="${pts}" vector-effect="non-scaling-stroke"/>`;
}
