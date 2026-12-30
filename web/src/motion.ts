// Motion helpers. With prefers-reduced-motion: reduce nothing moves; things are drawn in their final state.
import { tok, usd } from './format';

export const calm = (): boolean => matchMedia('(prefers-reduced-motion: reduce)').matches;

const FMT: Record<string, (v: number) => string> = {
  usd0: (v) => usd(v, 0),
  tok: (v) => tok(v),
  int: (v) => Math.round(v).toLocaleString('en-US'),
};

/** A number that counts up from 0 (see countUp). */
export const num = (v: number, fmt: 'usd0' | 'tok' | 'int'): string =>
  `<span class="cu" data-count="${+v}" data-fmt="${fmt}">${FMT[fmt]!(+v)}</span>`;

/** Ease every [data-count] in root from 0 to its value over 1.1s (ease-out cubic). */
export function countUp(root: ParentNode): void {
  root.querySelectorAll<HTMLElement>('[data-count]').forEach((el) => {
    const to = Number(el.dataset.count), f = FMT[el.dataset.fmt ?? 'int'] ?? FMT.int!;
    if (calm()) { el.textContent = f(to); return; }
    const t0 = performance.now(), dur = 1100;
    const step = (t: number) => {
      const p = Math.min(1, (t - t0) / dur), e = 1 - (1 - p) ** 3;
      el.textContent = f(to * e);
      if (p < 1) requestAnimationFrame(step);
    };
    requestAnimationFrame(step);
  });
}

/** Drop the entrance classes so a redraw (a tap, not a new view) doesn't replay them. */
export function settle(root: ParentNode): void {
  root.querySelectorAll('.grow,.growup,.rise,.pop').forEach((el) => el.classList.remove('grow', 'growup', 'rise', 'pop'));
}
